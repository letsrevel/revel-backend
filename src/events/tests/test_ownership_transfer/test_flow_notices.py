"""Notice emails of the owner-driven ownership transfer (#1668)."""

import re
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models import RevelUser
from common.models import SiteSettings
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferToken
from events.service.organization_service import ownership_transfer_flow as flow
from events.tasks.ownership_transfer import NOTICE_KINDS, send_ownership_transfer_notice
from events.tests.test_ownership_transfer.flow_helpers import Status, make_org, make_transfer, make_user

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

SEND_EMAIL = "events.tasks.ownership_transfer.send_email"
RECIPIENT_EMAIL = "tr_recipient@example.com"
TOKEN_RE = re.compile(r"token=([\w-]+)")


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=True):
        yield


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_owner")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return make_org(owner)


def _send(transfer: OrganizationOwnershipTransfer, kind: str) -> list[dict[str, t.Any]]:
    with patch(SEND_EMAIL) as send_email:
        send_ownership_transfer_notice(str(transfer.pk), kind)
    return [dict(call.kwargs) for call in send_email.call_args_list]


def _to(mails: list[dict[str, t.Any]]) -> list[str]:
    return sorted(m["to"] for m in mails)


def _token(mail: dict[str, t.Any]) -> str:
    match = TOKEN_RE.search(mail["body"])
    assert match is not None, mail["body"]
    return match.group(1)


def test_confirm_goes_to_owner_only_and_its_link_token_redeems(org: Organization, owner: RevelUser) -> None:
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION, recipient_email=RECIPIENT_EMAIL)
    mails = _send(transfer, "confirm")
    assert _to(mails) == [owner.email]
    flow.confirm_transfer(_token(mails[0]))
    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED


def test_offer_goes_to_recipient_only_and_its_token_previews(org: Organization) -> None:
    transfer = make_transfer(org, Status.OFFERED, recipient_email=RECIPIENT_EMAIL, offered_at=None)
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(offered_at=transfer.created_at)
    transfer.refresh_from_db()
    mails = _send(transfer, "offer")
    assert _to(mails) == [RECIPIENT_EMAIL]
    assert flow.preview_offer(_token(mails[0])).pk == transfer.pk


def test_link_never_outlives_the_transfer_deadline(org: Organization) -> None:
    transfer = make_transfer(
        org, Status.OFFERED, recipient_email=RECIPIENT_EMAIL, expires_at=timezone.now() + timedelta(seconds=20)
    )
    mails = _send(transfer, "offer")
    token = OwnershipTransferToken.objects.get(transfer=transfer)
    assert token.expires_at < timezone.now() + timedelta(seconds=30)  # not stretched to the old one-minute floor
    assert _to(mails) == [RECIPIENT_EMAIL]


def test_no_link_is_sent_when_the_deadline_has_passed(org: Organization) -> None:
    transfer = make_transfer(
        org, Status.OFFERED, recipient_email=RECIPIENT_EMAIL, expires_at=timezone.now() - timedelta(seconds=5)
    )
    mails = _send(transfer, "offer")
    assert not OwnershipTransferToken.objects.filter(transfer=transfer).exists()
    assert TOKEN_RE.search(mails[0]["body"]) is None


def test_started_goes_to_contacts_not_recipient_and_dedupes(org: Organization, owner: RevelUser) -> None:
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION, recipient_email=RECIPIENT_EMAIL)
    Organization.objects.filter(pk=org.pk).update(
        contact_email="contact@example.com", billing_email="billing@example.com", contact_email_verified=True
    )
    assert _to(_send(transfer, "started")) == ["billing@example.com", "contact@example.com"]

    Organization.objects.filter(pk=org.pk).update(
        contact_email="Ops@Example.com", billing_email="ops@example.com", contact_email_verified=True
    )
    mails = _send(transfer, "started")
    assert len(mails) == 1
    assert mails[0]["to"].lower() == "ops@example.com"
    assert owner.email not in _to(mails)
    # Each message carries its own cancel link.
    Organization.objects.filter(pk=org.pk).update(
        contact_email="contact@example.com", billing_email="billing@example.com", contact_email_verified=True
    )
    tokens = {_token(m) for m in _send(transfer, "started")}
    assert len(tokens) == 2


def test_unverified_contact_address_gets_no_notice(org: Organization) -> None:
    """An unverified contact address could belong to anyone: no notice and no cancel link go there."""
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION, recipient_email=RECIPIENT_EMAIL)
    Organization.objects.filter(pk=org.pk).update(
        contact_email="contact@example.com", billing_email="billing@example.com", contact_email_verified=False
    )
    assert _to(_send(transfer, "started")) == ["billing@example.com"]
    # Control: the same address gets the notice once it is verified.
    Organization.objects.filter(pk=org.pk).update(contact_email_verified=True)
    assert _to(_send(transfer, "started")) == ["billing@example.com", "contact@example.com"]


def test_cancelled_emails_the_recipient_only_after_the_offer_went_out(org: Organization, owner: RevelUser) -> None:
    before = make_transfer(org, Status.CANCELLED, recipient_email=RECIPIENT_EMAIL)
    assert _to(_send(before, "cancelled")) == [owner.email]

    other = make_org(make_user(type(owner), "tr_owner_b"), "flow-org-b")
    after = make_transfer(other, Status.CANCELLED, recipient_email=RECIPIENT_EMAIL, offered_at=before.created_at)
    assert _to(_send(after, "cancelled")) == sorted([after.from_user_email, RECIPIENT_EMAIL])


def test_stale_kind_sends_nothing(org: Organization) -> None:
    pending = make_transfer(org, Status.PENDING_CONFIRMATION, recipient_email=RECIPIENT_EMAIL)
    assert len(_send(pending, "confirm")) == 1  # control
    OrganizationOwnershipTransfer.objects.filter(pk=pending.pk).update(status=Status.OFFERED)
    assert _send(pending, "confirm") == []
    assert _send(pending, "started") == []


def test_unknown_kind_and_missing_transfer_send_nothing(org: Organization) -> None:
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION)
    assert _send(transfer, "nope") == []
    with patch(SEND_EMAIL) as send_email:
        send_ownership_transfer_notice("00000000-0000-0000-0000-000000000000", "confirm")
    send_email.assert_not_called()


def test_links_use_the_platform_frontend_not_the_custom_domain(org: Organization) -> None:
    site = SiteSettings.get_solo()
    site.frontend_base_url = "https://platform.example.test"
    site.save()
    Organization.objects.filter(pk=org.pk).update(custom_domain="events.customer.test", custom_domain_enabled=True)
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION)
    mails = _send(transfer, "confirm")
    assert len(mails) == 1
    assert "https://platform.example.test/ownership-transfer/confirm?token=" in mails[0]["body"]
    assert "events.customer.test" not in mails[0]["body"]
    assert "events.customer.test" not in mails[0]["html_body"]


@pytest.mark.parametrize("kind", list(NOTICE_KINDS))
def test_admin_reason_never_appears_in_a_body(org: Organization, kind: str) -> None:
    reason = "SECRET-ADMIN-REASON-7f3a"
    Organization.objects.filter(pk=org.pk).update(contact_email="contact@example.com", contact_email_verified=True)
    transfer = make_transfer(
        org,
        Status.ACCEPTED,
        recipient_email=RECIPIENT_EMAIL,
        admin_reason=reason,
        to_user=make_user(type(org.owner), "tr_recipient"),
    )
    # Move to the state the kind needs so the notice is not skipped as stale.
    needs = NOTICE_KINDS[kind].needs_status
    if needs and Status.ACCEPTED not in needs:
        OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(status=needs[0])
        transfer.refresh_from_db()
    mails = _send(transfer, kind)
    assert mails, f"{kind} sent nothing"
    for mail in mails:
        assert reason not in mail["body"]
        assert reason not in mail["html_body"]
        assert reason not in mail["subject"]
