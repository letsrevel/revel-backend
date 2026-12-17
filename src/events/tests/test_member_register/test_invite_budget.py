"""Register invitations share the organization's daily budget of invitation emails to people without an account."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from freezegun import freeze_time
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, MembershipRecord, Organization
from events.schema import DirectInvitationCreateSchema
from events.service import invitation_service
from events.service import member_register_linking as linking
from events.service.invite_budget import reserve_cold_invite_budget

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db


def _spent(organization: Organization) -> t.Any:
    return cache.get(f"invite-cap:{organization.pk}:{timezone.now():%Y%m%d}")


@pytest.fixture(autouse=True)
def dispatch() -> t.Generator[MagicMock]:
    with patch.object(linking, "_dispatch_invite") as mock:
        yield mock


def _dispatched(dispatch: MagicMock) -> list[str]:
    return sorted(call.args[0].email for call in dispatch.call_args_list)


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


def _invited(organization: Organization) -> list[str]:
    return sorted(
        MembershipRecord.objects.filter(organization=organization, invited_at__isnull=False).values_list(
            "email", flat=True
        )
    )


def _slot_free(organization: Organization, email: str) -> bool:
    return cache.get(linking._invite_cooldown_key(organization.pk, email)) is None


def test_bulk_over_budget_sends_the_part_that_fits_in_register_order(
    settings: t.Any,
    organization: Organization,
    make_record: RecordFactory,
    claimant: RevelUser,
    dispatch: MagicMock,
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 2
    now = timezone.now()
    for i in (1, 2, 3):
        make_record(email=f"x{i}@example.com", valid_from=now - timedelta(days=10 - i))
    make_record(email=claimant.email.upper(), valid_from=now - timedelta(days=1))

    assert linking.send_bulk_invites(organization) == 3

    assert _invited(organization) == sorted(["x1@example.com", "x2@example.com", claimant.email.upper()])
    assert _dispatched(dispatch) == _invited(organization)
    third = MembershipRecord.objects.get(organization=organization, email="x3@example.com")
    assert third.invite_token is None and third.invited_at is None
    assert _slot_free(organization, "x3@example.com")
    assert not _slot_free(organization, "x1@example.com")
    assert _spent(organization) == 2


def test_bulk_next_day_picks_up_the_rest(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 2
    now = timezone.now()
    for i in (1, 2, 3):
        make_record(email=f"x{i}@example.com", valid_from=now - timedelta(days=10 - i))
    assert linking.send_bulk_invites(organization) == 2

    with freeze_time(now + timedelta(days=1, minutes=1)):
        assert linking.send_bulk_invites(organization) == 1

    assert _invited(organization) == ["x1@example.com", "x2@example.com", "x3@example.com"]


def test_bulk_with_no_budget_and_only_cold_records_is_refused(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    linking.send_invite(make_record(email="used@example.com"))
    emails = ["x1@example.com", "x2@example.com"]
    for email in emails:
        make_record(email=email)

    with pytest.raises(HttpError) as exc:
        linking.send_bulk_invites(organization)

    assert exc.value.status_code == 400
    assert _invited(organization) == ["used@example.com"]
    assert not MembershipRecord.objects.filter(organization=organization, email__in=emails, invite_token__isnull=False)
    assert all(_slot_free(organization, e) for e in emails)
    assert _spent(organization) == 1


def test_bulk_with_no_budget_still_invites_account_holders(
    settings: t.Any,
    organization: Organization,
    make_record: RecordFactory,
    claimant: RevelUser,
    dispatch: MagicMock,
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 1
    linking.send_invite(make_record(email="used@example.com"))
    make_record(email=claimant.email.upper())
    make_record(email="cold@example.com")
    dispatch.reset_mock()

    assert linking.send_bulk_invites(organization) == 1

    assert _dispatched(dispatch) == [claimant.email.upper()]

    assert _invited(organization) == sorted(["used@example.com", claimant.email.upper()])
    assert _slot_free(organization, "cold@example.com")
    assert _spent(organization) == 1


def test_bulk_with_cap_disabled_invites_everyone(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 0
    for i in (1, 2, 3):
        make_record(email=f"x{i}@example.com")
    assert linking.send_bulk_invites(organization) == 3
    assert len(_invited(organization)) == 3


def test_reserve_grants_the_part_that_fits(settings: t.Any, organization: Organization) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 5
    assert reserve_cold_invite_budget(organization.pk, 3) == 3
    assert reserve_cold_invite_budget(organization.pk, 4) == 2
    assert _spent(organization) == 5


def test_reserve_grants_nothing_when_budget_is_used_up(settings: t.Any, organization: Organization) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 2
    assert reserve_cold_invite_budget(organization.pk, 2) == 2
    assert reserve_cold_invite_budget(organization.pk, 3) == 0
    assert _spent(organization) == 2


def test_reserve_with_cap_disabled_grants_everything(settings: t.Any, organization: Organization) -> None:
    settings.PENDING_INVITATION_DAILY_CAP = 0
    assert reserve_cold_invite_budget(organization.pk, 7) == 7
    assert _spent(organization) is None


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


def test_bulk_failure_keeps_a_slot_another_invite_claimed_meanwhile(
    settings: t.Any, organization: Organization, make_record: RecordFactory
) -> None:
    """A dropped address is released before the write; a failed write must not release it a second time."""
    settings.PENDING_INVITATION_DAILY_CAP = 1
    now = timezone.now()
    make_record(email="x1@example.com", valid_from=now - timedelta(days=2))
    make_record(email="x2@example.com", valid_from=now - timedelta(days=1))

    def successor_claims_then_write_fails(*args: t.Any, **kwargs: t.Any) -> None:
        # x2 was dropped (over budget) and its slot released: a single invite claims it before the write fails.
        assert linking._claim_invite_slot(organization, "x2@example.com")
        raise RuntimeError("write failed")

    with (
        patch.object(MembershipRecord.objects, "bulk_update", side_effect=successor_claims_then_write_fails),
        pytest.raises(RuntimeError),
    ):
        linking.send_bulk_invites(organization)

    assert _slot_free(organization, "x1@example.com")
    assert not _slot_free(organization, "x2@example.com")
