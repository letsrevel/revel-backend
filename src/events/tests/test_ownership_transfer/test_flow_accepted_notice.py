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
from events.tasks.ownership_transfer import CANCEL_LINK_SLACK, send_ownership_transfer_notice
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


def test_beat_resends_the_warning_once_an_hour(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    fresh = _accepted(org, recipient, timedelta(minutes=5))  # the task's own retries may still run
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_not_called()

    OrganizationOwnershipTransfer.objects.filter(pk=fresh.pk).update(accepted_at=timezone.now() - timedelta(hours=1))
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_called_once_with(str(fresh.pk), "accepted")
    # The next beat run within the hour does not queue it again (a resend may still be retrying).
    with patch(NOTICE_DELAY) as delay:
        flow.complete_due_transfers()
    delay.assert_not_called()


def test_late_warning_restarts_the_cooling_off(org: Organization, recipient: RevelUser) -> None:
    """Bound 1: a warning more than an hour late still leaves the owner the full 48 hours after it."""
    transfer = _accepted(org, recipient, timedelta(hours=2))
    before = timezone.now()
    flow.stamp_accepted_notice(str(transfer.pk), timezone.now())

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
    flow.stamp_accepted_notice(str(transfer.pk), timezone.now())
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


def test_late_notice_cancel_link_covers_the_restarted_window(org: Organization, recipient: RevelUser) -> None:
    """A warning more than an hour late restarts the window; every cancel link must last until the new end."""
    # Delivered by a retry just after 24 hours, before the beat task gave up: completes_at is still set.
    transfer = _accepted(org, recipient, timedelta(hours=24, minutes=10))
    with patch(SEND_EMAIL), patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry):
        send_ownership_transfer_notice(str(transfer.pk), "accepted")

    stamped = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk)
    shortest = OwnershipTransferToken.objects.filter(transfer=transfer).order_by("expires_at").first()
    assert shortest is not None
    assert stamped.completes_at is not None
    assert shortest.expires_at >= stamped.completes_at


def test_run_without_the_owner_does_not_invent_an_end_date(org: Organization, recipient: RevelUser) -> None:
    """After the give-up, a retry for the billing address only restarts nothing; its link is not sized to 48h."""
    transfer = _accepted(org, recipient, flow.ACCEPTED_NOTICE_GIVE_UP + timedelta(minutes=1))
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(completes_at=None, expires_at=None)
    with patch(SEND_EMAIL):
        send_ownership_transfer_notice(str(transfer.pk), "accepted", only=["billing@example.com"])

    still = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk)
    assert still.accepted_notice_sent_at is None
    assert still.completes_at is None
    token = OwnershipTransferToken.objects.get(transfer=transfer)
    assert token.expires_at < timezone.now() + flow.COOLING_OFF


def test_broker_failure_frees_the_resend_slot_and_keeps_going(
    org: Organization, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    first = _accepted(org, recipient, timedelta(hours=1))
    other_org = make_org(make_user(django_user_model, "tr_owner2"), slug="flow-org-2")
    second = _accepted(other_org, make_user(django_user_model, "tr_recipient2"), timedelta(hours=1))
    queued: list[str] = []
    failed: list[str] = []

    def delay(transfer_id: str, kind: str) -> None:
        if not failed:  # the broker fails for the first transfer of the run
            failed.append(transfer_id)
            raise ConnectionError("broker down")
        queued.append(transfer_id)

    with patch(NOTICE_DELAY, side_effect=delay):
        flow.complete_due_transfers()
        other = ({str(first.pk), str(second.pk)} - set(failed)).pop()
        assert queued == [other]  # the run went on after the failure
        flow.complete_due_transfers()  # the failed slot was freed: it is queued on the next run

    assert queued == [other, failed[0]]


def test_last_retry_logs_that_it_gave_up(org: Organization, recipient: RevelUser) -> None:
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    with (
        patch(SEND_EMAIL, side_effect=_failing_for("billing@example.com")),
        patch("events.tasks.ownership_transfer.logger") as log,
    ):
        result = send_ownership_transfer_notice.apply(
            args=(str(transfer.pk), "accepted"), kwargs={"only": ["billing@example.com"]}, retries=3, throw=False
        )

    assert result.failed()
    log.error.assert_any_call(
        "ownership_transfer_notice_gave_up", transfer_id=str(transfer.pk), kind="accepted", failed=1
    )


def test_owner_send_failing_holds_back_the_others(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    """No one reads the warning's end date before the previous owner got it: the others wait for the retry."""
    transfer = _accepted(org, recipient, timedelta(minutes=1))
    with patch(SEND_EMAIL, side_effect=_failing_for(owner.email)) as send_email:
        with patch.object(send_ownership_transfer_notice, "retry", side_effect=Retry) as retry, pytest.raises(Retry):
            send_ownership_transfer_notice(str(transfer.pk), "accepted")

    assert [c.kwargs["to"] for c in send_email.call_args_list] == [owner.email]
    assert set(retry.call_args.kwargs["kwargs"]["only"]) == {owner.email, recipient.email, "billing@example.com"}


def test_run_after_the_stamp_keeps_the_stored_end(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    """A second owner run (e.g. a resend racing a retry) must not render a later end than the stored one."""
    transfer = _accepted(org, recipient, timedelta(hours=2))
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(accepted_notice_sent_at=timezone.now())
    stored = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk).completes_at
    assert stored is not None
    with patch(SEND_EMAIL):
        send_ownership_transfer_notice(str(transfer.pk), "accepted", only=[owner.email])

    token = OwnershipTransferToken.objects.get(transfer=transfer)
    assert token.expires_at <= stored + CANCEL_LINK_SLACK + timedelta(minutes=1)
    assert OrganizationOwnershipTransfer.objects.get(pk=transfer.pk).completes_at == stored


def test_overlapping_late_run_extends_the_stored_end(org: Organization, owner: RevelUser, recipient: RevelUser) -> None:
    """Run A stamps first with the original end; run B rendered later, past the 1h boundary.

    B's email shows a restarted end. The stored end must move to it, or completion comes before the date B promised.
    """
    transfer = _accepted(org, recipient, timedelta(minutes=59))
    original = transfer.completes_at
    assert original is not None
    a_now = timezone.now()
    b_now = a_now + timedelta(minutes=2)
    b_shown = b_now + flow.COOLING_OFF

    flow.stamp_accepted_notice(str(transfer.pk), a_now, shown_end=original)
    flow.stamp_accepted_notice(str(transfer.pk), b_now, shown_end=b_shown)

    stamped = OrganizationOwnershipTransfer.objects.get(pk=transfer.pk)
    assert stamped.accepted_notice_sent_at == a_now
    assert stamped.completes_at == b_shown

    # An earlier shown end never shortens the stored one.
    flow.stamp_accepted_notice(str(transfer.pk), b_now, shown_end=original)
    assert OrganizationOwnershipTransfer.objects.get(pk=transfer.pk).completes_at == b_shown
