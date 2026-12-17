"""Register invitations share the organization's daily budget of invitation emails to people without an account."""

import typing as t
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, MembershipRecord, Organization
from events.schema import DirectInvitationCreateSchema
from events.service import invitation_service
from events.service import member_register_linking as linking

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db


def _spent(organization: Organization) -> t.Any:
    return cache.get(f"invite-cap:{organization.pk}:{timezone.now():%Y%m%d}")


@pytest.fixture(autouse=True)
def _no_dispatch() -> t.Generator[None]:
    with patch.object(linking, "_dispatch_invite"):
        yield


def test_single_invite_over_budget_is_refused_and_slot_released(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    linking.send_invite(make_record(email="one@example.com"))
    second = make_record(email="two@example.com")

    with pytest.raises(HttpError) as exc:
        linking.send_invite(second)

    assert exc.value.status_code == 400
    assert "limit 1 per day" in exc.value.message
    second.refresh_from_db()
    assert second.invite_token is None and second.invited_at is None
    assert cache.get(linking._invite_cooldown_key(organization.pk, "two@example.com")) is None
    assert _spent(organization) == 1

    settings.PENDING_INVITATION_DAILY_CAP = 2
    linking.send_invite(second)
    second.refresh_from_db()
    assert second.invite_token is not None


def test_single_invite_to_account_holder_is_free(
    settings: t.Any, organization: Organization, make_record: RecordFactory, claimant: RevelUser
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    linking.send_invite(make_record(email=claimant.email.upper()))
    assert _spent(organization) is None


def test_resend_is_charged(settings: t.Any, organization: Organization, make_record: RecordFactory) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 5
    record = make_record(email="again@example.com")
    linking.send_invite(record)
    linking.release_invite_slot(organization, record.email)
    linking.send_invite(record)
    assert _spent(organization) == 2


def test_bulk_over_budget_refuses_everything(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 2
    emails = ["x1@example.com", "x2@example.com", "x3@example.com"]
    for email in emails:
        make_record(email=email)

    with pytest.raises(HttpError) as exc:
        linking.send_bulk_invites(organization)

    assert exc.value.status_code == 400
    assert not MembershipRecord.objects.filter(organization=organization, invited_at__isnull=False).exists()
    assert not MembershipRecord.objects.filter(organization=organization, invite_token__isnull=False).exists()
    for email in emails:
        assert cache.get(linking._invite_cooldown_key(organization.pk, email)) is None
    assert not _spent(organization)


def test_bulk_does_not_count_account_holders(
    settings: t.Any, organization: Organization, make_record: RecordFactory, claimant: RevelUser
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    make_record(email=claimant.email.upper())
    make_record(email="new@example.com")

    assert linking.send_bulk_invites(organization) == 2
    assert _spent(organization) == 1


def test_event_invitations_and_register_invites_share_one_budget(
    settings: t.Any, organization: Organization, event: Event, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    linking.send_invite(make_record(email="reg@example.com"))

    with pytest.raises(HttpError) as exc:
        invitation_service.create_direct_invitations(event, DirectInvitationCreateSchema(emails=["ev@example.com"]))
    assert exc.value.status_code == 400


def test_register_invite_refused_after_event_invitations_spend_the_budget(
    settings: t.Any, organization: Organization, event: Event, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    invitation_service.create_direct_invitations(event, DirectInvitationCreateSchema(emails=["ev@example.com"]))
    record = make_record(email="reg@example.com")

    with pytest.raises(HttpError) as exc:
        linking.send_invite(record)

    assert exc.value.status_code == 400
    record.refresh_from_db()
    assert record.invited_at is None
