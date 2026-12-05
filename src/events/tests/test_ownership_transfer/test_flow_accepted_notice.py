"""Delivery of the transfer notices: per-address isolation, retries and the acceptance warning gate (#1668)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.test import override_settings
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferToken
from events.service.organization_service import ownership_transfer_flow as flow
from events.tasks.ownership_transfer import send_ownership_transfer_notice
from events.tests.test_ownership_transfer.flow_helpers import Status, make_org, make_transfer, make_user

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

SEND_EMAIL = "events.tasks.ownership_transfer.send_email"
NOTICE_DELAY = "events.tasks.ownership_transfer.send_ownership_transfer_notice.delay"


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=True):
        yield


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    organization = make_org(owner)
    Organization.objects.filter(pk=organization.pk).update(billing_email="billing@example.com")
    return organization


def _accepted(org: Organization, recipient: RevelUser, accepted_ago: timedelta) -> OrganizationOwnershipTransfer:
    accepted_at = timezone.now() - accepted_ago
    return make_transfer(
        org,
        Status.ACCEPTED,
        recipient_email=recipient.email,
        to_user=recipient,
        accepted_at=accepted_at,
        completes_at=accepted_at + flow.COOLING_OFF,
        accepted_notice_sent_at=None,
    )


def _failing_for(*bad: str) -> t.Callable[..., None]:
    def send(**kwargs: t.Any) -> None:
        if kwargs["to"] in bad:
            raise ConnectionError("smtp down")

    return send


# ---------------------------------------------------------------- per-address isolation and retry (x09)


def test_a_failing_address_does_not_stop_the_others_and_only_it_is_retried(
    org: Organization, owner: RevelUser, recipient: RevelUser
) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    with patch(SEND_EMAIL, side_effect=_failing_for("billing@example.com")) as send_email:
        with patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry) as retry:
            with pytest.raises(Retry):
                send_ownership_transfer_notice(str(transfer.pk), "accepted")

    tried = [c.kwargs["to"] for c in send_email.call_args_list]
    assert set(tried) == {owner.email, recipient.email, "billing@example.com"}
    assert retry.call_args.kwargs["args"] == (str(transfer.pk), "accepted")
    assert retry.call_args.kwargs["kwargs"] == {"only": ["billing@example.com"]}
    assert isinstance(retry.call_args.kwargs["exc"], ConnectionError)


def test_a_retry_sends_only_to_the_listed_addresses(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    with patch(SEND_EMAIL) as send_email:
        send_ownership_transfer_notice(str(transfer.pk), "accepted", only=["Billing@Example.com"])

    assert [c.kwargs["to"] for c in send_email.call_args_list] == ["billing@example.com"]


# ---------------------------------------------------------------- the acceptance warning gate (x08)


def test_accepted_notice_reaching_the_owner_stamps_it(org: Organization, recipient: RevelUser) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    completes_at = transfer.completes_at
    with patch(SEND_EMAIL), patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry):
        send_ownership_transfer_notice(str(transfer.pk), "accepted")

    transfer.refresh_from_db()
    assert transfer.accepted_notice_sent_at is not None
    assert transfer.completes_at == completes_at  # on time: the cooling-off is unchanged


def test_accepted_notice_failing_for_the_owner_is_not_stamped(
    org: Organization, owner: RevelUser, recipient: RevelUser
) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    with patch(SEND_EMAIL, side_effect=_failing_for(owner.email)):
        with patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry), pytest.raises(Retry):
            send_ownership_transfer_notice(str(transfer.pk), "accepted")

    transfer.refresh_from_db()
    assert transfer.accepted_notice_sent_at is None


def test_completion_waits_for_the_warning(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(  # due, but no warning sent
        completes_at=timezone.now() - timedelta(minutes=1)
    )
    with patch(NOTICE_DELAY):
        assert flow.complete_due_transfers() == 0
    transfer.refresh_from_db()
    assert transfer.status == Status.ACCEPTED
    # Control: the same row completes once the warning is stamped.
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(accepted_notice_sent_at=timezone.now())
    assert flow.complete_due_transfers() == 1


def test_beat_resends_the_warning_to_the_owner_only(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    fresh = _accepted(org, recipient, timedelta(minutes=5))  # the task's own retries may still run
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_not_called()

    OrganizationOwnershipTransfer.objects.filter(pk=fresh.pk).update(accepted_at=timezone.now() - timedelta(hours=1))
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_called_once_with(str(fresh.pk), "accepted", only=[owner.email])
    # The next beat run within the hour does not queue it again (a resend may still be retrying).
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_not_called()


def test_late_warning_restarts_the_cooling_off(org: Organization, recipient: RevelUser) -> None:
    """Bound 1: a warning more than an hour late still leaves the owner the full 48 hours after it."""
    transfer = _accepted(org, recipient, timedelta(hours=2))
    before = timezone.now()
    flow.stamp_accepted_notice(str(transfer.pk))

    transfer.refresh_from_db()
    assert transfer.completes_at is not None
    assert transfer.completes_at >= before + flow.COOLING_OFF


def test_beat_gives_up_after_a_day_and_the_transfer_never_completes(org: Organization, recipient: RevelUser) -> None:
    """Bound 2: no resend after 24 hours; an error is logged once and the transfer stays accepted."""
    transfer = _accepted(org, recipient, flow.ACCEPTED_NOTICE_GIVE_UP + timedelta(minutes=1))
    with patch(NOTICE_DELAY) as delay, patch.object(flow.logger, "error") as log_error:
        flow.complete_due_transfers()
        flow.complete_due_transfers()

    delay.assert_not_called()
    log_error.assert_called_once_with("ownership_transfer_accepted_notice_undelivered", transfer_id=str(transfer.pk))
    transfer.refresh_from_db()
    assert transfer.status == Status.ACCEPTED
    assert transfer.completes_at is None

    # A delivery after that restarts the full cooling-off.
    before = timezone.now()
    flow.stamp_accepted_notice(str(transfer.pk))
    revived = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk)
    assert revived.completes_at is not None
    assert revived.completes_at >= before + flow.COOLING_OFF


def test_notice_after_give_up_carries_a_cancel_link_for_the_restarted_window(
    org: Organization, recipient: RevelUser
) -> None:
    """After the beat task gave up, completes_at is cleared; the late notice must still cover the new 48 hours."""
    transfer = _accepted(org, recipient, flow.ACCEPTED_NOTICE_GIVE_UP + timedelta(minutes=1))
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(completes_at=None, expires_at=None)
    before = timezone.now()
    with patch(SEND_EMAIL), patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry):
        send_ownership_transfer_notice(str(transfer.pk), "accepted")

    shortest = OwnershipTransferToken.objects.filter(transfer=transfer).order_by("expires_at").first()
    assert shortest is not None
    assert shortest.expires_at >= before + flow.COOLING_OFF
    stamped = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk)
    assert stamped.completes_at is not None
    assert shortest.expires_at >= stamped.completes_at


def test_real_retry_resends_only_the_failed_address(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    """No mocked retry: the retried call must accept its own arguments (callers queue positionally)."""
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    calls: list[str] = []

    def flaky(**kwargs: t.Any) -> None:
        calls.append(kwargs["to"])
        if kwargs["to"] == "billing@example.com" and calls.count("billing@example.com") == 1:
            raise ConnectionError("smtp down")

    # Without throw, apply() runs the retry's own signature eagerly (a bad signature fails with TypeError).
    with patch(SEND_EMAIL, side_effect=flaky):
        result = send_ownership_transfer_notice.apply(args=(str(transfer.pk), "accepted"), throw=False)

    assert result.successful(), result.traceback
    assert calls.count("billing@example.com") == 2
    assert calls.count(owner.email) == 1
    assert calls.count(recipient.email) == 1
