"""Service tests for the platform-admin ownership transfer (``transfer_ownership_now``, #1668)."""

import typing as t
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import Referral, ReferralCode, RevelUser
from events.models import (
    Blacklist,
    Organization,
    OrganizationMember,
    OrganizationOwnershipTransfer,
    OrganizationStaff,
    OwnershipTransferStatus,
)
from events.service.organization_service.ownership_transfer import OwnershipTransferError, transfer_ownership_now

pytestmark = pytest.mark.django_db

Role = OrganizationOwnershipTransfer.PreviousOwnerRole
Ended = OrganizationOwnershipTransfer.EndedReason
SERVICE = "events.service.organization_service.ownership_transfer"


def _user(model: type[RevelUser], name: str, **extra: t.Any) -> RevelUser:
    return model.objects.create_user(username=name, email=f"{name}@example.com", password="pw", **extra)


@pytest.fixture
def admin(django_user_model: type[RevelUser]) -> RevelUser:
    return _user(django_user_model, "tr_admin", is_superuser=True, is_staff=True)


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return _user(django_user_model, "tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return _user(django_user_model, "tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Transfer Org", slug="transfer-org", owner=owner)


def _transfer(
    admin: RevelUser,
    org: Organization,
    recipient: RevelUser,
    *,
    role: str = Role.STAY_STAFF,
    disconnect: bool = False,
    reason: str = "Support request",
) -> OrganizationOwnershipTransfer:
    return transfer_ownership_now(
        admin=admin,
        organization=org,
        recipient=recipient,
        previous_owner_role=role,
        disconnect_integrations=disconnect,
        reason=reason,
    )


def test_stay_staff_happy_path(admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization) -> None:
    """The recipient owns the organization, the previous owner becomes staff, the audit row is complete."""
    OrganizationStaff.objects.create(organization=org, user=recipient)

    transfer = _transfer(admin, org, recipient, reason="  Owner asked by phone  ")

    org.refresh_from_db()
    assert org.owner_id == recipient.pk
    assert OrganizationStaff.objects.filter(organization=org, user=owner).exists()
    assert not OrganizationStaff.objects.filter(organization=org, user=recipient).exists()
    transfer.refresh_from_db()
    assert transfer.status == OwnershipTransferStatus.COMPLETED
    assert transfer.initiated_by_id == admin.pk
    assert transfer.admin_reason == "Owner asked by phone"
    assert transfer.from_user_id == owner.pk
    assert transfer.from_user_email == owner.email
    assert transfer.to_user_id == recipient.pk
    assert transfer.recipient_email == recipient.email
    assert transfer.completed_at is not None
    assert transfer.previous_owner_role == Role.STAY_STAFF
    assert transfer.disconnect_integrations is False
    assert transfer.pinned_referral_id is None


def test_leave_removes_previous_owner_and_forces_disconnect(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """A leaving owner gets no staff row and integrations are disconnected even when not asked."""
    transfer = _transfer(admin, org, recipient, role=Role.LEAVE, disconnect=False)

    org.refresh_from_db()
    assert org.owner_id == recipient.pk
    assert not OrganizationStaff.objects.filter(organization=org, user=owner).exists()
    assert transfer.disconnect_integrations is True


def test_recipient_who_owns_another_organization_is_allowed(
    admin: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """The admin path lets a person own several organizations."""
    Organization.objects.create(name="Other", slug="other-org", owner=recipient)

    _transfer(admin, org, recipient)

    org.refresh_from_db()
    assert org.owner_id == recipient.pk


def test_non_superuser_admin_is_refused(owner: RevelUser, recipient: RevelUser, org: Organization) -> None:
    """A staff user without superuser rights cannot transfer."""
    staff = RevelUser.objects.create_user(
        username="tr_staff", email="tr_staff@example.com", password="pw", is_staff=True
    )
    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(staff, org, recipient)
    assert exc.value.code == "forbidden"
    org.refresh_from_db()
    assert org.owner_id == owner.pk
    assert not OrganizationOwnershipTransfer.objects.exists()


@pytest.mark.parametrize("reason", ["", "   \n"])
def test_blank_reason_is_refused(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, reason: str
) -> None:
    """The reason is required."""
    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(admin, org, recipient, reason=reason)
    assert exc.value.code == "reason_required"
    org.refresh_from_db()
    assert org.owner_id == owner.pk


def test_positive_control_plain_recipient_passes(admin: RevelUser, recipient: RevelUser, org: Organization) -> None:
    """The refusal tests below use the same setup; with a plain recipient it passes."""
    assert _transfer(admin, org, recipient).status == OwnershipTransferStatus.COMPLETED


@pytest.mark.parametrize(
    "bad",
    [
        {"deletion_requested_at": timezone.now()},
        {"erased_at": timezone.now()},
        {"is_active": False},
        {"guest": True},
    ],
    ids=["deletion_requested", "erased", "inactive", "guest"],
)
def test_recipient_that_cannot_own_is_refused(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, bad: dict[str, t.Any]
) -> None:
    """A recipient who is being deleted, erased, inactive or a guest is refused."""
    for field, value in bad.items():
        setattr(recipient, field, value)
    recipient.save()

    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(admin, org, recipient)

    assert exc.value.code == "cannot_own"
    org.refresh_from_db()
    assert org.owner_id == owner.pk
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_banned_member_recipient_is_refused(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """A BANNED membership blocks the transfer."""
    OrganizationMember.objects.create(
        organization=org, user=recipient, status=OrganizationMember.MembershipStatus.BANNED
    )
    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(admin, org, recipient)
    assert exc.value.code == "banned"
    org.refresh_from_db()
    assert org.owner_id == owner.pk


def test_active_member_recipient_is_allowed(admin: RevelUser, recipient: RevelUser, org: Organization) -> None:
    """Control for the banned case: an ACTIVE membership does not block."""
    OrganizationMember.objects.create(organization=org, user=recipient)
    assert _transfer(admin, org, recipient).status == OwnershipTransferStatus.COMPLETED


def test_hard_blacklisted_recipient_is_refused(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """A hard blacklist entry (matching by email) blocks the transfer."""
    Blacklist.objects.create(organization=org, email=recipient.email.upper(), created_by=owner)
    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(admin, org, recipient)
    assert exc.value.code == "banned"
    org.refresh_from_db()
    assert org.owner_id == owner.pk


def test_blacklist_of_another_organization_does_not_block(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """Control: a blacklist entry in a different organization is irrelevant."""
    other = Organization.objects.create(name="Other", slug="other-bl", owner=owner)
    Blacklist.objects.create(organization=other, email=recipient.email, created_by=owner)
    assert _transfer(admin, org, recipient).status == OwnershipTransferStatus.COMPLETED


def test_recipient_is_current_owner_is_refused(admin: RevelUser, owner: RevelUser, org: Organization) -> None:
    """Transferring to the current owner is refused."""
    with pytest.raises(OwnershipTransferError) as exc:
        _transfer(admin, org, owner)
    assert exc.value.code == "already_owner"


def test_open_user_flow_transfer_is_superseded(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """An open owner-driven transfer is cancelled with reason SUPERSEDED, ended by the admin."""
    other = _user(django_user_model, "tr_other")
    open_row = OrganizationOwnershipTransfer.objects.create(
        organization=org,
        status=OwnershipTransferStatus.OFFERED,
        from_user=owner,
        from_user_email=owner.email,
        recipient_email=other.email,
        previous_owner_role=Role.STAY_STAFF,
    )

    new = _transfer(admin, org, recipient)

    open_row.refresh_from_db()
    assert open_row.status == OwnershipTransferStatus.CANCELLED
    assert open_row.ended_reason == Ended.SUPERSEDED
    assert open_row.ended_by_id == admin.pk
    assert open_row.ended_at is not None
    assert new.status == OwnershipTransferStatus.COMPLETED


def test_referral_is_pinned_from_previous_owner(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """An unpinned organization gets the previous owner's referral."""
    referrer = _user(django_user_model, "tr_referrer")
    code = ReferralCode.objects.create(user=referrer, code="TRREF")
    referral = Referral.objects.create(referral_code=code, referred_user=owner)
    assert org.referral_id is None

    transfer = _transfer(admin, org, recipient)

    org.refresh_from_db()
    assert org.referral_id == referral.pk
    assert transfer.pinned_referral_id == referral.pk


def test_first_transfer_pins_creator_referral(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """A -> B pins A's referral (the creator's)."""
    referrer = _user(django_user_model, "tr_referrer_a")
    referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="TRA"), referred_user=owner
    )

    _transfer(admin, org, recipient)

    org.refresh_from_db()
    assert org.referral_id == referral.pk


def test_second_transfer_does_not_pin_the_new_owner_referral(
    admin: RevelUser, recipient: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """A (no referral) -> B (has referral) -> C leaves the organization unpinned."""
    referrer = _user(django_user_model, "tr_referrer_b")
    Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="TRB"), referred_user=recipient
    )
    third = _user(django_user_model, "tr_third")
    _transfer(admin, org, recipient)
    org.refresh_from_db()
    assert org.referral_id is None  # a referral recorded later is covered by the signal tests

    transfer = _transfer(admin, org, third)

    org.refresh_from_db()
    assert org.owner_id == third.pk
    assert org.referral_id is None
    assert transfer.pinned_referral_id is None


def test_existing_referral_pin_is_unchanged(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """An already pinned organization keeps its pin, even if the previous owner has another referral."""
    r1 = _user(django_user_model, "tr_ref1")
    r2 = _user(django_user_model, "tr_ref2")
    pinned = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=r1, code="TRONE"), referred_user=recipient
    )
    Referral.objects.create(referral_code=ReferralCode.objects.create(user=r2, code="TRTWO"), referred_user=owner)
    org.referral = pinned
    org.save()

    transfer = _transfer(admin, org, recipient)

    org.refresh_from_db()
    assert org.referral_id == pinned.pk
    assert transfer.pinned_referral_id == pinned.pk


def test_notice_queued_and_no_disconnect_for_stay_staff(
    admin: RevelUser, recipient: RevelUser, org: Organization, django_capture_on_commit_callbacks: t.Any
) -> None:
    """After commit the "completed" notice is queued; integrations are not disconnected."""
    with (
        patch("events.tasks.ownership_transfer.send_ownership_transfer_notice.delay") as delay,
        patch(f"{SERVICE}.current_app") as celery_app,
        django_capture_on_commit_callbacks(execute=True),
    ):
        transfer = _transfer(admin, org, recipient)

    delay.assert_called_once_with(str(transfer.pk), "completed")
    celery_app.send_task.assert_not_called()


def test_disconnect_task_sent_when_disconnecting(
    admin: RevelUser, recipient: RevelUser, org: Organization, django_capture_on_commit_callbacks: t.Any
) -> None:
    """With disconnect requested, the integrations task is sent by name after commit."""
    with (
        patch("events.tasks.ownership_transfer.send_ownership_transfer_notice.delay") as delay,
        patch(f"{SERVICE}.current_app") as celery_app,
        django_capture_on_commit_callbacks(execute=True),
    ):
        transfer = _transfer(admin, org, recipient, disconnect=True)

    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )
    delay.assert_called_once_with(str(transfer.pk), "completed")


def test_leave_sends_disconnect_task(
    admin: RevelUser, recipient: RevelUser, org: Organization, django_capture_on_commit_callbacks: t.Any
) -> None:
    """A leaving owner always triggers the disconnect."""
    celery_app: MagicMock
    with (
        patch("events.tasks.ownership_transfer.send_ownership_transfer_notice.delay"),
        patch(f"{SERVICE}.current_app") as celery_app,
        django_capture_on_commit_callbacks(execute=True),
    ):
        transfer = _transfer(admin, org, recipient, role=Role.LEAVE)

    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )


def test_no_side_effects_before_commit(admin: RevelUser, recipient: RevelUser, org: Organization) -> None:
    """Without running on_commit callbacks nothing is queued."""
    with (
        patch("events.tasks.ownership_transfer.send_ownership_transfer_notice.delay") as delay,
        patch(f"{SERVICE}.current_app") as celery_app,
    ):
        _transfer(admin, org, recipient, disconnect=True)

    delay.assert_not_called()
    celery_app.send_task.assert_not_called()


def test_recipient_deleted_before_the_lock_is_a_refusal_not_a_crash(
    admin: RevelUser, owner: RevelUser, recipient: RevelUser, org: Organization
) -> None:
    """The form resolved the recipient, then the account row was hard-deleted before the lock."""
    RevelUser.objects.filter(pk=recipient.pk).delete()

    with pytest.raises(OwnershipTransferError) as excinfo:
        _transfer(admin, org, recipient)

    assert excinfo.value.code == "cannot_own"
    org.refresh_from_db()
    assert org.owner_id == owner.pk
    assert not OrganizationOwnershipTransfer.objects.exists()
