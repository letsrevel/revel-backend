"""Completion, re-checks and expiry of the owner-driven ownership transfer (#1668)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models import Referral, ReferralCode, RevelUser
from events.models import (
    Blacklist,
    MembershipRecord,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationOwnershipTransfer,
    OrganizationStaff,
    OrganizationToken,
)
from events.models.organization import PermissionMap, PermissionsSchema, _get_default_permissions
from events.service.member_register_linking import LinkOutcome, auto_link_records_for_user
from events.service.organization_service import ownership_transfer
from events.service.organization_service import ownership_transfer_flow as flow
from events.service.organization_service import tokens as token_service
from events.tests.test_ownership_transfer.flow_helpers import (
    CaptureOnCommit,
    Role,
    Status,
    make_org,
    make_transfer,
    make_user,
    queued_notices,
)
from notifications.enums import NotificationType
from notifications.signals import notification_requested

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

Ended = OrganizationOwnershipTransfer.EndedReason
SEND_TASK = "events.service.organization_service.ownership_transfer.current_app"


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
    return make_org(owner)


def _due(org: Organization, recipient: RevelUser, **fields: t.Any) -> OrganizationOwnershipTransfer:
    fields.setdefault("completes_at", timezone.now() - timedelta(minutes=1))
    return make_transfer(org, Status.ACCEPTED, recipient_email=recipient.email, to_user=recipient, **fields)


def _complete(capture: CaptureOnCommit) -> tuple[int, list[str]]:
    with queued_notices(capture) as kinds:
        done = flow.complete_due_transfers()
    return done, kinds


def test_the_register_link_of_the_new_owner_starts_again(
    org: Organization, recipient: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """The owner needs no name check, so an entry that waited for it is linked."""
    RevelUser.objects.filter(pk=recipient.pk).update(first_name="Marlow", last_name="Quillfeather", email_verified=True)
    recipient.refresh_from_db()
    Blacklist.objects.create(organization=org, first_name="Marlowe", last_name="Quillfeather")
    record = MembershipRecord.objects.create(
        organization=org,
        full_name="Marlow Quillfeather",
        email=recipient.email,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
    )
    assert [r.outcome for r in auto_link_records_for_user(recipient.pk)] == [LinkOutcome.NAME_CHECK]
    _due(org, recipient)

    with patch(SEND_TASK), django_capture_on_commit_callbacks(execute=True):
        assert flow.complete_due_transfers() == 1

    record.refresh_from_db()
    assert record.user_id == recipient.pk


# ---------------------------------------------------------------- flag and timing


def test_flag_off_does_nothing(org: Organization, recipient: RevelUser) -> None:
    transfer = _due(org, recipient)
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=False):
        assert flow.complete_due_transfers() == 0
    org.refresh_from_db()
    transfer.refresh_from_db()
    assert transfer.status == Status.ACCEPTED
    assert org.owner_id != recipient.pk
    # Control: the same row completes with the flag on.
    assert flow.complete_due_transfers() == 1


def test_not_yet_due_is_untouched(
    org: Organization, recipient: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    transfer = _due(org, recipient, completes_at=timezone.now() + timedelta(hours=1))
    done, kinds = _complete(django_capture_on_commit_callbacks)
    assert (done, kinds) == (0, [])
    transfer.refresh_from_db()
    org.refresh_from_db()
    assert transfer.status == Status.ACCEPTED
    assert org.owner_id != recipient.pk
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(
        completes_at=timezone.now() - timedelta(seconds=1)
    )
    assert flow.complete_due_transfers() == 1


# ---------------------------------------------------------------- completion


def test_a_failing_row_does_not_stop_the_next_row_or_the_cleanup_sweep(
    org: Organization, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    """One row that raises is logged and skipped; the other due row completes and the sweep still runs."""
    other_org = make_org(make_user(django_user_model, "tr_owner2"), slug="flow-org-2")
    other_recipient = make_user(django_user_model, "tr_recipient2")
    first, second = _due(org, recipient), _due(other_org, other_recipient)
    lost = make_transfer(
        org,
        Status.COMPLETED,
        disconnect_integrations=True,
        completed_at=timezone.now() - timedelta(minutes=10),
    )
    real_apply = ownership_transfer.apply_ownership_change
    calls: list[str] = []

    def apply_failing_first(*args: t.Any, **kwargs: t.Any) -> None:
        calls.append("x")
        if len(calls) == 1:
            raise RuntimeError("boom")
        real_apply(*args, **kwargs)

    with (
        patch(f"{flow.__name__}.apply_ownership_change", side_effect=apply_failing_first),
        patch(SEND_TASK) as celery_app,
    ):
        assert flow.complete_due_transfers() == 1

    statuses = sorted(
        OrganizationOwnershipTransfer.objects.filter(pk__in=[first.pk, second.pk]).values_list("status", flat=True)
    )
    assert statuses == sorted([Status.ACCEPTED, Status.COMPLETED])
    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(lost.pk)]
    )


def test_previous_owner_who_stays_gets_no_promoted_to_staff_notification(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    """The transfer notice tells the previous owner; the staff row must not add a "promoted" notification."""
    sent: list[t.Any] = []

    def receiver(sender: t.Any, **kwargs: t.Any) -> None:
        sent.append((kwargs["user"].pk, kwargs["notification_type"]))

    _due(org, recipient)
    notification_requested.connect(receiver, weak=False)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            assert flow.complete_due_transfers() == 1
        assert OrganizationStaff.objects.filter(organization=org, user=owner).exists()
        assert (owner.pk, NotificationType.MEMBERSHIP_PROMOTED) not in sent
        # Control: an ordinary staff row does send it.
        with django_capture_on_commit_callbacks(execute=True):
            OrganizationStaff.objects.create(organization=org, user=make_user(type(owner), "tr_staff"))
        assert [n for _, n in sent].count(NotificationType.MEMBERSHIP_PROMOTED) == 1
    finally:
        notification_requested.disconnect(receiver)


def test_completion_stay_staff(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    OrganizationStaff.objects.create(organization=org, user=recipient)
    transfer = _due(org, recipient)
    with patch(SEND_TASK) as celery_app:
        done, kinds = _complete(django_capture_on_commit_callbacks)
    assert done == 1
    org.refresh_from_db()
    transfer.refresh_from_db()
    assert org.owner_id == recipient.pk
    assert transfer.status == Status.COMPLETED
    assert transfer.completed_at is not None
    assert OrganizationStaff.objects.filter(organization=org, user=owner).exists()
    assert not OrganizationStaff.objects.filter(organization=org, user=recipient).exists()
    assert kinds == ["completed"]
    celery_app.send_task.assert_not_called()


def test_completion_leave_removes_previous_owner_and_disconnects(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    transfer = _due(org, recipient, previous_owner_role=Role.LEAVE, disconnect_integrations=True)
    with patch(SEND_TASK) as celery_app:
        done, _kinds = _complete(django_capture_on_commit_callbacks)
    assert done == 1
    org.refresh_from_db()
    assert org.owner_id == recipient.pk
    assert not OrganizationStaff.objects.filter(organization=org, user=owner).exists()
    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )


def test_disconnect_is_sent_for_stay_staff_only_when_asked(
    org: Organization, recipient: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    transfer = _due(org, recipient, previous_owner_role=Role.STAY_STAFF, disconnect_integrations=True)
    with patch(SEND_TASK) as celery_app:
        _complete(django_capture_on_commit_callbacks)
    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )


def test_unpinned_referral_is_pinned_from_previous_owner(
    org: Organization, owner: RevelUser, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    referrer = make_user(django_user_model, "tr_referrer")
    referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="FLOWREF"), referred_user=owner
    )
    assert org.referral_id is None
    transfer = _due(org, recipient)
    assert flow.complete_due_transfers() == 1
    org.refresh_from_db()
    transfer.refresh_from_db()
    assert org.referral_id == referral.pk
    assert transfer.pinned_referral_id == referral.pk


def test_pinned_referral_is_unchanged(
    org: Organization, owner: RevelUser, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    r1 = make_user(django_user_model, "tr_ref1")
    r2 = make_user(django_user_model, "tr_ref2")
    pinned = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=r1, code="FLOWONE"), referred_user=recipient
    )
    Referral.objects.create(referral_code=ReferralCode.objects.create(user=r2, code="FLOWTWO"), referred_user=owner)
    Organization.objects.filter(pk=org.pk).update(referral=pinned)
    transfer = _due(org, recipient)
    assert flow.complete_due_transfers() == 1
    org.refresh_from_db()
    transfer.refresh_from_db()
    assert org.referral_id == pinned.pk
    assert transfer.pinned_referral_id == pinned.pk


# ---------------------------------------------------------------- re-check failures


def _break_other_org(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    make_org(recipient, "tr-recipient-own")


def _break_email_changed(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    RevelUser.objects.filter(pk=recipient.pk).update(email="changed@example.com", username="changed@example.com")


def _break_unverified(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    RevelUser.objects.filter(pk=recipient.pk).update(email_verified=False)


def _break_banned(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    OrganizationMember.objects.create(
        organization=org, user=recipient, status=OrganizationMember.MembershipStatus.BANNED
    )


def _break_owner_changed(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    third = make_user(type(recipient), "tr_third")
    Organization.objects.filter(pk=org.pk).update(owner=third)


def _break_deleting(org: Organization, recipient: RevelUser, _owner: RevelUser) -> None:
    RevelUser.objects.filter(pk=recipient.pk).update(deletion_requested_at=timezone.now())


_BREAKERS = [
    pytest.param(_break_other_org, "cannot_own", id="owns_another_org"),
    pytest.param(_break_email_changed, "email_changed", id="email_changed"),
    pytest.param(_break_unverified, "email_changed", id="email_unverified"),
    pytest.param(_break_banned, "banned", id="banned"),
    pytest.param(_break_owner_changed, "owner_changed", id="owner_changed"),
    pytest.param(_break_deleting, "cannot_own", id="deletion_requested"),
]


@pytest.mark.parametrize(("breaker", "code"), _BREAKERS)
def test_recheck_failure_ends_as_failed(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_capture_on_commit_callbacks: CaptureOnCommit,
    breaker: t.Callable[[Organization, RevelUser, RevelUser], None],
    code: str,
) -> None:
    transfer = _due(org, recipient)
    breaker(org, recipient, owner)
    owner_before = Organization.objects.get(pk=org.pk).owner_id

    done, kinds = _complete(django_capture_on_commit_callbacks)

    assert done == 0
    transfer.refresh_from_db()
    assert transfer.status == Status.FAILED
    assert transfer.failure_code == code
    assert transfer.ended_reason == Ended.RECHECK_FAILED
    assert transfer.ended_at is not None
    assert Organization.objects.get(pk=org.pk).owner_id == owner_before
    assert kinds == ["failed"]


def test_unbroken_row_completes(org: Organization, recipient: RevelUser) -> None:
    """Control for the failure cases: the same setup without a breaker completes."""
    transfer = _due(org, recipient)
    assert flow.complete_due_transfers() == 1
    transfer.refresh_from_db()
    assert transfer.status == Status.COMPLETED


# ---------------------------------------------------------------- expiry


@pytest.mark.parametrize("status", [Status.PENDING_CONFIRMATION, Status.OFFERED])
def test_overdue_open_rows_expire(
    org: Organization, status: str, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    transfer = make_transfer(org, status, expires_at=timezone.now() - timedelta(minutes=1))
    done, kinds = _complete(django_capture_on_commit_callbacks)
    assert done == 0
    transfer.refresh_from_db()
    assert transfer.status == Status.EXPIRED
    assert transfer.ended_reason == Ended.EXPIRED
    assert kinds == ["expired"]


@pytest.mark.parametrize("status", [Status.PENDING_CONFIRMATION, Status.OFFERED])
def test_rows_before_expiry_are_untouched(
    org: Organization, status: str, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    transfer = make_transfer(org, status, expires_at=timezone.now() + timedelta(hours=1))
    done, kinds = _complete(django_capture_on_commit_callbacks)
    assert (done, kinds) == (0, [])
    transfer.refresh_from_db()
    assert transfer.status == status


# ---------------------------------------------------------------- previous owner's staff row, links, recipient gone


def _custom_staff_row(org: Organization, owner: RevelUser) -> None:
    custom = PermissionsSchema(default=PermissionMap(create_event=True, edit_organization=True)).model_dump(mode="json")
    assert custom != _get_default_permissions()
    OrganizationStaff.objects.create(organization=org, user=owner, permissions=custom)


def test_leave_removes_existing_staff_row_of_previous_owner(
    org: Organization, owner: RevelUser, recipient: RevelUser
) -> None:
    _custom_staff_row(org, owner)
    _due(org, recipient, previous_owner_role=Role.LEAVE, disconnect_integrations=True)
    assert flow.complete_due_transfers() == 1
    assert not OrganizationStaff.objects.filter(organization=org, user=owner).exists()


def test_stay_staff_resets_existing_staff_row_to_default_permissions(
    org: Organization, owner: RevelUser, recipient: RevelUser
) -> None:
    _custom_staff_row(org, owner)
    _due(org, recipient, previous_owner_role=Role.STAY_STAFF)
    assert flow.complete_due_transfers() == 1
    row = OrganizationStaff.objects.get(organization=org, user=owner)
    assert row.permissions == _get_default_permissions()


def test_staff_links_stop_working_but_membership_links_stay(
    org: Organization, owner: RevelUser, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    staff_link = OrganizationToken.objects.create(
        organization=org, name="staff", issuer=owner, grants_staff_status=True, grants_membership=False
    )
    tier = MembershipTier.objects.get(organization=org, name="General membership")
    member_link = OrganizationToken.objects.create(organization=org, name="member", issuer=owner, membership_tier=tier)
    _due(org, recipient, previous_owner_role=Role.LEAVE, disconnect_integrations=True)
    assert flow.complete_due_transfers() == 1
    # The previous owner (now a plain user) cannot claim the staff link any more.
    assert token_service.claim_invitation(owner, str(staff_link.pk)) is None
    assert not OrganizationStaff.objects.filter(organization=org, user=owner).exists()
    staff_link.refresh_from_db()
    member_link.refresh_from_db()
    assert staff_link.expires_at is not None and staff_link.expires_at <= timezone.now()
    assert member_link.expires_at is None
    assert token_service.claim_invitation(owner, str(member_link.pk)) is not None


def test_recipient_gone_ends_as_failed(
    org: Organization,
    owner: RevelUser,
    recipient: RevelUser,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    transfer = _due(org, recipient)
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(to_user=None)
    done, kinds = _complete(django_capture_on_commit_callbacks)
    assert done == 0
    transfer.refresh_from_db()
    assert transfer.status == Status.FAILED
    assert transfer.failure_code == "recipient_gone"
    assert transfer.ended_reason == Ended.RECHECK_FAILED
    assert kinds == ["failed"]
    assert Organization.objects.get(pk=org.pk).owner_id == owner.pk
    assert not transfer.is_open
