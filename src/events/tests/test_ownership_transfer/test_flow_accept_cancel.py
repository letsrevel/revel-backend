"""Offer preview, accept and the cancel paths of the owner-driven ownership transfer (#1668)."""

import typing as t
from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import EmailChange, RevelUser
from events.models import (
    Blacklist,
    Organization,
    OrganizationMember,
    OrganizationOwnershipTransfer,
    OwnershipTransferToken,
)
from events.service.organization_service import ownership_transfer_flow as flow
from events.service.organization_service.ownership_transfer import OwnershipTransferError
from events.tests.test_ownership_transfer.flow_helpers import (
    CaptureOnCommit,
    Role,
    Status,
    make_org,
    make_transfer,
    make_user,
    queued_notices,
    totp_code,
    wrong_totp_code,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

Purpose = OwnershipTransferToken.Purpose
Ended = OrganizationOwnershipTransfer.EndedReason
RECIPIENT_EMAIL = "tr_recipient@example.com"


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


@pytest.fixture
def offered(org: Organization) -> OrganizationOwnershipTransfer:
    return make_transfer(org, Status.OFFERED, recipient_email=RECIPIENT_EMAIL)


@pytest.fixture
def offer_token(offered: OrganizationOwnershipTransfer) -> str:
    return OwnershipTransferToken.issue(offered, Purpose.OFFER, timedelta(days=7))


def _accept(user: RevelUser, raw: str, **overrides: t.Any) -> OrganizationOwnershipTransfer:
    kwargs: dict[str, t.Any] = {"otp": None, "acknowledge": True, "disconnect_integrations": False}
    kwargs.update(overrides)
    return flow.accept_offer(user, raw, **kwargs)


def _refuses(code: str, user: RevelUser, raw: str, offered: OrganizationOwnershipTransfer, **kw: t.Any) -> None:
    """The accept is refused with ``code`` and leaves the offer open and the token usable."""
    with pytest.raises(OwnershipTransferError) as exc:
        _accept(user, raw, **kw)
    assert exc.value.code == code
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED
    assert offered.to_user_id is None
    assert not OwnershipTransferToken.objects.filter(transfer=offered, used_at__isnull=False).exists()


def _set(user: RevelUser, **fields: t.Any) -> None:
    RevelUser.objects.filter(pk=user.pk).update(**fields)
    user.refresh_from_db()


# ---------------------------------------------------------------- preview


def test_preview_does_not_burn_the_token(offered: OrganizationOwnershipTransfer, offer_token: str) -> None:
    assert flow.preview_offer(offer_token).pk == offered.pk
    assert flow.preview_offer(offer_token).pk == offered.pk
    assert OwnershipTransferToken.objects.get(transfer=offered).used_at is None


def test_preview_refuses_other_purposes_and_closed_offers(
    org: Organization, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    cancel_raw = OwnershipTransferToken.issue(offered, Purpose.CANCEL, timedelta(days=1))
    with pytest.raises(OwnershipTransferError) as exc:
        flow.preview_offer(cancel_raw)
    assert exc.value.code == "invalid_token"
    flow.cancel_by_owner(org.owner, org)
    with pytest.raises(OwnershipTransferError):
        flow.preview_offer(offer_token)


# ---------------------------------------------------------------- accept: happy path


def test_accept_happy_path(
    recipient: RevelUser,
    offered: OrganizationOwnershipTransfer,
    offer_token: str,
    django_capture_on_commit_callbacks: CaptureOnCommit,
) -> None:
    with queued_notices(django_capture_on_commit_callbacks) as kinds:
        _accept(recipient, offer_token)
    offered.refresh_from_db()
    assert offered.status == Status.ACCEPTED
    assert offered.to_user_id == recipient.pk
    assert offered.accepted_at is not None
    assert offered.recipient_acknowledged_at is not None
    assert offered.completes_at == offered.accepted_at + timedelta(hours=48)
    assert offered.disconnect_integrations is False
    assert kinds == ["accepted"]
    assert OwnershipTransferToken.objects.get(transfer=offered, purpose=Purpose.OFFER).used_at is not None


def test_accept_can_ask_to_disconnect_integrations(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    _accept(recipient, offer_token, disconnect_integrations=True)
    offered.refresh_from_db()
    assert offered.disconnect_integrations is True


def test_accept_keeps_forced_disconnect_when_previous_owner_leaves(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    OrganizationOwnershipTransfer.objects.filter(pk=offered.pk).update(previous_owner_role=Role.LEAVE)
    _accept(recipient, offer_token, disconnect_integrations=False)
    offered.refresh_from_db()
    assert offered.disconnect_integrations is True


def test_email_case_difference_is_accepted(
    django_user_model: type[RevelUser], offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    mixed = make_user(django_user_model, "Tr_Recipient")
    assert mixed.email != RECIPIENT_EMAIL
    _accept(mixed, offer_token)
    offered.refresh_from_db()
    assert offered.status == Status.ACCEPTED
    assert offered.to_user_id == mixed.pk


# ---------------------------------------------------------------- accept: refusals


def test_acknowledgement_required(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    _refuses("acknowledgement_required", recipient, offer_token, offered, acknowledge=False)
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_unverified_email_is_refused(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    _set(recipient, email_verified=False)
    _refuses("email_mismatch", recipient, offer_token, offered)
    _set(recipient, email_verified=True)
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_accept_after_transfer_deadline_is_refused_with_a_live_token(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    OrganizationOwnershipTransfer.objects.filter(pk=offered.pk).update(expires_at=timezone.now() - timedelta(seconds=5))
    with pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, offer_token)
    assert exc.value.code == "invalid_token"
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED


def test_other_email_is_refused(
    django_user_model: type[RevelUser], recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    stranger = make_user(django_user_model, "tr_stranger")
    _refuses("email_mismatch", stranger, offer_token, offered)
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_plus_alias_is_not_folded(django_user_model: type[RevelUser], org: Organization) -> None:
    transfer = make_transfer(org, Status.OFFERED, recipient_email="alias@example.com")
    raw = OwnershipTransferToken.issue(transfer, Purpose.OFFER, timedelta(days=7))
    plus = make_user(django_user_model, "alias+x")
    _refuses("email_mismatch", plus, raw, transfer)
    exact = make_user(django_user_model, "alias")
    assert _accept(exact, raw).status == Status.ACCEPTED


def test_recipient_owning_another_organization_is_refused(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    other = make_org(recipient, "tr-other")
    _refuses("cannot_own", recipient, offer_token, offered)
    Organization.objects.filter(pk=other.pk).delete()
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


@pytest.mark.parametrize(
    "fields",
    [
        {"deletion_requested_at": timezone.now()},
        {"erased_at": timezone.now()},
        {"guest": True},
        {"is_active": False},
    ],
    ids=["deletion_requested", "erased", "guest", "inactive"],
)
def test_account_that_cannot_own_is_refused(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str, fields: dict[str, t.Any]
) -> None:
    undo = {"deletion_requested_at": None, "erased_at": None, "guest": False, "is_active": True}
    _set(recipient, **fields)
    _refuses("cannot_own", recipient, offer_token, offered)
    _set(recipient, **undo)
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_banned_member_is_refused(
    org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    member = OrganizationMember.objects.create(
        organization=org, user=recipient, status=OrganizationMember.MembershipStatus.BANNED
    )
    _refuses("banned", recipient, offer_token, offered)
    member.status = OrganizationMember.MembershipStatus.ACTIVE
    member.save(update_fields=["status"])
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_hard_blacklisted_is_refused(
    org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    entry = Blacklist.objects.create(organization=org, email=recipient.email, created_by=org.owner)
    _refuses("banned", recipient, offer_token, offered)
    entry.delete()
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


@pytest.mark.parametrize(
    "stamp", ["credentials_changed_at", "email_changed_at", "totp_changed_at", "identities_changed_at"]
)
def test_recent_security_change_blocks_accept(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str, stamp: str
) -> None:
    _set(recipient, **{stamp: timezone.now() - timedelta(hours=1)})
    _refuses("recently_changed", recipient, offer_token, offered)
    _set(recipient, **{stamp: timezone.now() - timedelta(hours=49)})
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_live_email_revert_blocks_accept(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    now = timezone.now()
    change = EmailChange.objects.create(
        user=recipient,
        old_email="old@example.com",
        new_email=recipient.email,
        changed_at=now,
        expires_at=now + timedelta(days=3),
    )
    _refuses("recently_changed", recipient, offer_token, offered)
    change.reverted_at = now
    change.save(update_fields=["reverted_at"])
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


def test_totp_active_recipient_needs_a_valid_code(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    _set(recipient, totp_active=True)
    _refuses("invalid_otp", recipient, offer_token, offered, otp=None)
    _refuses("invalid_otp", recipient, offer_token, offered, otp=wrong_totp_code(recipient))
    assert _accept(recipient, offer_token, otp=totp_code(recipient)).status == Status.ACCEPTED


def test_used_offer_token_cannot_accept_again(
    django_user_model: type[RevelUser], recipient: RevelUser, offer_token: str
) -> None:
    _accept(recipient, offer_token)
    with pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, offer_token)
    assert exc.value.code == "invalid_token"


def test_accept_after_cancel_is_refused(
    org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    flow.cancel_by_owner(org.owner, org)
    with pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, offer_token)
    assert exc.value.code == "invalid_token"
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED


def test_cancel_token_cannot_accept(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    cancel_raw = OwnershipTransferToken.issue(offered, Purpose.CANCEL, timedelta(days=1))
    with pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, cancel_raw)
    assert exc.value.code == "invalid_token"
    assert _accept(recipient, offer_token).status == Status.ACCEPTED


# ---------------------------------------------------------------- cancel by token


def test_cancel_link_cancels_and_burns(
    offered: OrganizationOwnershipTransfer, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    raw = OwnershipTransferToken.issue(offered, Purpose.CANCEL, timedelta(days=1))
    with queued_notices(django_capture_on_commit_callbacks) as kinds:
        flow.cancel_by_token(raw)
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED
    assert offered.ended_reason == Ended.LINK
    assert offered.ended_at is not None
    assert kinds == ["cancelled"]
    with pytest.raises(OwnershipTransferError) as exc:
        flow.cancel_by_token(raw)
    assert exc.value.code == "invalid_token"


def test_offer_link_declines_as_recipient(offered: OrganizationOwnershipTransfer, offer_token: str) -> None:
    flow.cancel_by_token(offer_token)
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED
    assert offered.ended_reason == Ended.RECIPIENT
    with pytest.raises(OwnershipTransferError):
        flow.cancel_by_token(offer_token)


def test_cancel_link_works_during_cooling_off_and_refuses_confirm_tokens(org: Organization) -> None:
    accepted = make_transfer(org, Status.ACCEPTED)
    confirm_raw = OwnershipTransferToken.issue(accepted, Purpose.CONFIRM, timedelta(days=1))
    with pytest.raises(OwnershipTransferError) as exc:
        flow.cancel_by_token(confirm_raw)
    assert exc.value.code == "invalid_token"
    accepted.refresh_from_db()
    assert accepted.status == Status.ACCEPTED
    flow.cancel_by_token(OwnershipTransferToken.issue(accepted, Purpose.CANCEL, timedelta(days=1)))
    accepted.refresh_from_db()
    assert accepted.status == Status.CANCELLED


def test_cancel_link_of_a_finished_transfer_is_refused(offered: OrganizationOwnershipTransfer) -> None:
    raw = OwnershipTransferToken.issue(offered, Purpose.CANCEL, timedelta(days=1))
    OrganizationOwnershipTransfer.objects.filter(pk=offered.pk).update(status=Status.COMPLETED)
    with pytest.raises(OwnershipTransferError) as exc:
        flow.cancel_by_token(raw)
    assert exc.value.code == "invalid_token"


# ---------------------------------------------------------------- cancel by owner / recipient


def test_owner_cancels_open_transfer(org: Organization, offered: OrganizationOwnershipTransfer) -> None:
    flow.cancel_by_owner(org.owner, org)
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED
    assert offered.ended_reason == Ended.OWNER
    assert offered.ended_by_id == org.owner_id


def test_someone_else_cannot_cancel_as_owner(
    django_user_model: type[RevelUser], org: Organization, offered: OrganizationOwnershipTransfer
) -> None:
    other = make_user(django_user_model, "tr_other")
    with pytest.raises(HttpError) as exc:
        flow.cancel_by_owner(other, org)
    assert exc.value.status_code == 404
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED
    flow.cancel_by_owner(org.owner, org)  # control
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED


def test_owner_cancel_without_open_transfer_is_404(org: Organization) -> None:
    with pytest.raises(HttpError) as exc:
        flow.cancel_by_owner(org.owner, org)
    assert exc.value.status_code == 404


def test_recipient_declines_offer_by_email(recipient: RevelUser, offered: OrganizationOwnershipTransfer) -> None:
    flow.cancel_by_recipient(recipient, offered.pk)
    offered.refresh_from_db()
    assert offered.status == Status.CANCELLED
    assert offered.ended_reason == Ended.RECIPIENT
    assert offered.ended_by_id == recipient.pk


def test_unverified_recipient_cannot_decline(recipient: RevelUser, offered: OrganizationOwnershipTransfer) -> None:
    _set(recipient, email_verified=False)
    with pytest.raises(HttpError) as exc:
        flow.cancel_by_recipient(recipient, offered.pk)
    assert exc.value.status_code == 404
    _set(recipient, email_verified=True)
    flow.cancel_by_recipient(recipient, offered.pk)


def test_other_user_cannot_cancel_as_recipient(
    django_user_model: type[RevelUser], recipient: RevelUser, offered: OrganizationOwnershipTransfer
) -> None:
    stranger = make_user(django_user_model, "tr_stranger")
    with pytest.raises(HttpError) as exc:
        flow.cancel_by_recipient(stranger, offered.pk)
    assert exc.value.status_code == 404
    offered.refresh_from_db()
    assert offered.status == Status.OFFERED
    flow.cancel_by_recipient(recipient, offered.pk)  # control


def test_accepted_recipient_cancels_during_cooling_off(
    django_user_model: type[RevelUser], org: Organization, recipient: RevelUser
) -> None:
    accepted = make_transfer(org, Status.ACCEPTED, to_user=recipient)
    stranger = make_user(django_user_model, "tr_stranger")
    with pytest.raises(HttpError):
        flow.cancel_by_recipient(stranger, accepted.pk)
    flow.cancel_by_recipient(recipient, accepted.pk)
    accepted.refresh_from_db()
    assert accepted.status == Status.CANCELLED


def test_recipient_cancel_of_unknown_transfer_is_404(recipient: RevelUser) -> None:
    with pytest.raises(HttpError) as exc:
        flow.cancel_by_recipient(recipient, uuid4())
    assert exc.value.status_code == 404


# ---------------------------------------------------------------- incoming / open


def test_list_incoming(
    django_user_model: type[RevelUser], org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer
) -> None:
    other_org = make_org(make_user(django_user_model, "tr_owner2"), "tr-org-2")
    accepted = make_transfer(other_org, Status.ACCEPTED, recipient_email="x@example.com", to_user=recipient)
    third = make_org(make_user(django_user_model, "tr_owner3"), "tr-org-3")
    make_transfer(third, Status.CANCELLED, recipient_email=RECIPIENT_EMAIL)

    assert {tr.pk for tr in flow.list_incoming(recipient)} == {offered.pk, accepted.pk}
    assert not flow.list_incoming(make_user(django_user_model, "tr_stranger")).exists()
    _set(recipient, email_verified=False)
    assert {tr.pk for tr in flow.list_incoming(recipient)} == {accepted.pk}


def test_get_open_transfer(org: Organization, offered: OrganizationOwnershipTransfer) -> None:
    assert flow.get_open_transfer(org).pk == offered.pk
    flow.cancel_by_owner(org.owner, org)
    with pytest.raises(HttpError) as exc:
        flow.get_open_transfer(org)
    assert exc.value.status_code == 404
