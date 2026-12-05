"""Start and confirm steps of the owner-driven ownership transfer (#1668)."""

import typing as t
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import EmailChange, RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferToken
from events.service.organization_service import ownership_transfer_flow as flow
from events.service.organization_service.ownership_transfer import OwnershipTransferError
from events.tests.test_ownership_transfer.flow_helpers import (
    PASSWORD,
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


def _start(owner: RevelUser, org: Organization, **overrides: t.Any) -> OrganizationOwnershipTransfer:
    kwargs: dict[str, t.Any] = {
        "recipient_email": "Tr_Recipient@Example.com",
        "recipient_email_confirm": "tr_recipient@example.com",
        "previous_owner_role": Role.STAY_STAFF,
        "password": PASSWORD,
        "otp": None,
        "acknowledge": True,
    }
    kwargs.update(overrides)
    return flow.start_transfer(owner, org, **kwargs)


def _refused(owner: RevelUser, org: Organization, **overrides: t.Any) -> str:
    with pytest.raises(OwnershipTransferError) as exc:
        _start(owner, org, **overrides)
    assert not OrganizationOwnershipTransfer.objects.filter(organization=org).exists()
    return exc.value.code


# ---------------------------------------------------------------- start: happy path


def test_start_happy_path(
    owner: RevelUser, org: Organization, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """The row waits for confirmation for 24h and the confirm and started notices are queued."""
    before = timezone.now()
    with queued_notices(django_capture_on_commit_callbacks) as kinds:
        transfer = _start(owner, org)

    transfer.refresh_from_db()
    assert transfer.status == Status.PENDING_CONFIRMATION
    assert transfer.from_user_id == owner.pk
    assert transfer.from_user_email == owner.email
    assert transfer.recipient_email == "tr_recipient@example.com"
    assert transfer.owner_acknowledged_at is not None
    assert transfer.expires_at is not None
    assert timedelta(hours=23, minutes=59) < transfer.expires_at - before < timedelta(hours=24, minutes=1)
    assert sorted(kinds) == ["confirm", "started"]


def test_start_stay_staff_does_not_force_disconnect_but_leave_does(
    owner: RevelUser, org: Organization, django_user_model: type[RevelUser]
) -> None:
    """Leaving always disconnects integrations; staying does not."""
    stay = _start(owner, org, previous_owner_role=Role.STAY_STAFF)
    assert stay.disconnect_integrations is False
    flow.cancel_by_owner(owner, org)
    leave = _start(owner, org, previous_owner_role=Role.LEAVE)
    assert leave.disconnect_integrations is True


# ---------------------------------------------------------------- start: refusals


def test_start_refusals_have_a_passing_control(owner: RevelUser, org: Organization) -> None:
    """The setup that the refusal tests below break one rule at a time starts fine."""
    assert _start(owner, org).status == Status.PENDING_CONFIRMATION


def test_acknowledgement_required(owner: RevelUser, org: Organization) -> None:
    assert _refused(owner, org, acknowledge=False) == "acknowledgement_required"


def test_email_mismatch(owner: RevelUser, org: Organization) -> None:
    assert _refused(owner, org, recipient_email_confirm="someone.else@example.com") == "email_mismatch"


def test_recipient_cannot_be_the_owner_own_email(owner: RevelUser, org: Organization) -> None:
    code = _refused(owner, org, recipient_email=owner.email.upper(), recipient_email_confirm=owner.email)
    assert code == "already_owner"


def test_wrong_password_is_refused(owner: RevelUser, org: Organization) -> None:
    assert _refused(owner, org, password="not-the-password") == "invalid_password"
    assert not OrganizationOwnershipTransfer.objects.exists()


def test_owner_without_usable_password_needs_to_set_one(owner: RevelUser, org: Organization) -> None:
    owner.set_unusable_password()
    owner.save(update_fields=["password"])
    assert _refused(owner, org) == "password_required"


def test_totp_active_owner_needs_a_valid_code(owner: RevelUser, org: Organization) -> None:
    owner.totp_active = True
    owner.save(update_fields=["totp_active"])
    assert _refused(owner, org, otp=None) == "invalid_otp"
    assert _refused(owner, org, otp=wrong_totp_code(owner)) == "invalid_otp"
    assert _start(owner, org, otp=totp_code(owner)).status == Status.PENDING_CONFIRMATION


@pytest.mark.parametrize(
    "stamp", ["credentials_changed_at", "email_changed_at", "totp_changed_at", "identities_changed_at"]
)
def test_recent_security_change_blocks_start_until_48h(owner: RevelUser, org: Organization, stamp: str) -> None:
    """Each credential stamp blocks within 48h; at 49h the same setup passes (control)."""
    RevelUser.objects.filter(pk=owner.pk).update(**{stamp: timezone.now() - timedelta(hours=47)})
    assert _refused(owner, org) == "recently_changed"

    RevelUser.objects.filter(pk=owner.pk).update(**{stamp: timezone.now() - timedelta(hours=49)})
    assert _start(owner, org).status == Status.PENDING_CONFIRMATION


def test_live_email_revert_blocks_start(owner: RevelUser, org: Organization) -> None:
    now = timezone.now()
    change = EmailChange.objects.create(
        user=owner,
        old_email="old@example.com",
        new_email=owner.email,
        changed_at=now,
        expires_at=now + timedelta(days=3),
    )
    assert _refused(owner, org) == "recently_changed"

    EmailChange.objects.filter(pk=change.pk).update(expires_at=now - timedelta(minutes=1))
    assert _start(owner, org).status == Status.PENDING_CONFIRMATION


def test_non_owner_is_forbidden(owner: RevelUser, org: Organization, django_user_model: type[RevelUser]) -> None:
    other = make_user(django_user_model, "tr_other")
    assert _refused(other, org) == "forbidden"
    assert _start(owner, org).status == Status.PENDING_CONFIRMATION


def test_second_start_while_one_is_open(owner: RevelUser, org: Organization) -> None:
    first = _start(owner, org)
    with pytest.raises(OwnershipTransferError) as exc:
        _start(owner, org)
    assert exc.value.code == "already_open"
    assert OrganizationOwnershipTransfer.objects.filter(organization=org).count() == 1
    assert OrganizationOwnershipTransfer.objects.get().pk == first.pk


@pytest.mark.parametrize("status", [Status.PENDING_CONFIRMATION, Status.OFFERED])
def test_stale_open_transfer_is_expired_and_a_new_start_succeeds(
    owner: RevelUser, org: Organization, status: str
) -> None:
    stale = make_transfer(org, status, expires_at=timezone.now() - timedelta(minutes=1))
    new = _start(owner, org)
    stale.refresh_from_db()
    assert stale.status == Status.EXPIRED
    assert stale.ended_reason == OrganizationOwnershipTransfer.EndedReason.EXPIRED
    assert new.pk != stale.pk
    assert new.status == Status.PENDING_CONFIRMATION


def test_unexpired_offered_transfer_still_blocks(owner: RevelUser, org: Organization) -> None:
    make_transfer(org, Status.OFFERED)
    with pytest.raises(OwnershipTransferError) as exc:
        _start(owner, org)
    assert exc.value.code == "already_open"


# ---------------------------------------------------------------- flag off


_FLAG_CALLS: dict[str, t.Callable[[RevelUser, Organization], t.Any]] = {
    "start_transfer": lambda u, o: _start(u, o),
    "confirm_transfer": lambda u, o: flow.confirm_transfer("x"),
    "preview_offer": lambda u, o: flow.preview_offer("x"),
    "accept_offer": lambda u, o: flow.accept_offer(u, "x", otp=None, acknowledge=True, disconnect_integrations=False),
    "cancel_by_token": lambda u, o: flow.cancel_by_token("x"),
    "cancel_by_owner": lambda u, o: flow.cancel_by_owner(u, o),
    "cancel_by_recipient": lambda u, o: flow.cancel_by_recipient(u, uuid4()),
    "list_incoming": lambda u, o: flow.list_incoming(u),
    "get_open_transfer": lambda u, o: flow.get_open_transfer(o),
}


@pytest.mark.parametrize("name", list(_FLAG_CALLS))
def test_every_public_function_is_404_with_the_flag_off(owner: RevelUser, org: Organization, name: str) -> None:
    call = _FLAG_CALLS[name]
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=False):
        with pytest.raises(HttpError) as exc:
            call(owner, org)
    assert exc.value.status_code == 404
    assert exc.value.message == "Not found."
    # Control: with the flag on the call does not answer the feature-off 404.
    try:
        call(owner, org)
    except HttpError as other:
        assert other.message != "Not found."
    except OwnershipTransferError:
        pass


# ---------------------------------------------------------------- confirm


def _pending_with_token(
    org: Organization, purpose: str = Purpose.CONFIRM, lifetime: timedelta = timedelta(hours=1)
) -> tuple[OrganizationOwnershipTransfer, str]:
    transfer = make_transfer(org, Status.PENDING_CONFIRMATION, expires_at=timezone.now() + timedelta(hours=24))
    return transfer, OwnershipTransferToken.issue(transfer, purpose, lifetime)


def test_confirm_moves_to_offered(org: Organization, django_capture_on_commit_callbacks: CaptureOnCommit) -> None:
    transfer, raw = _pending_with_token(org)
    before = timezone.now()
    with queued_notices(django_capture_on_commit_callbacks) as kinds:
        flow.confirm_transfer(raw)
    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED
    assert transfer.confirmed_at is not None
    assert transfer.offered_at is not None
    assert transfer.expires_at is not None
    assert timedelta(days=6, hours=23) < transfer.expires_at - before < timedelta(days=7, minutes=1)
    assert sorted(kinds) == ["offer", "offered"]


def test_confirm_token_is_single_use(org: Organization) -> None:
    transfer, raw = _pending_with_token(org)
    flow.confirm_transfer(raw)
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer(raw)
    assert exc.value.code == "invalid_token"
    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED


def test_expired_confirm_token_is_refused(org: Organization) -> None:
    transfer, raw = _pending_with_token(org, lifetime=timedelta(minutes=-1))
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer(raw)
    assert exc.value.code == "invalid_token"
    transfer.refresh_from_db()
    assert transfer.status == Status.PENDING_CONFIRMATION


def test_confirm_after_transfer_deadline_is_refused_with_a_live_token(org: Organization) -> None:
    transfer, raw = _pending_with_token(org)
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(
        expires_at=timezone.now() - timedelta(seconds=5)
    )
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer(raw)
    assert exc.value.code == "invalid_token"
    transfer.refresh_from_db()
    assert transfer.status == Status.PENDING_CONFIRMATION


def test_confirm_token_of_a_cancelled_transfer_is_refused(org: Organization) -> None:
    transfer, raw = _pending_with_token(org)
    transfer.status = Status.CANCELLED
    transfer.save(update_fields=["status"])
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer(raw)
    assert exc.value.code == "invalid_token"
    transfer.refresh_from_db()
    assert transfer.status == Status.CANCELLED


@pytest.mark.parametrize("purpose", [Purpose.CANCEL, Purpose.OFFER])
def test_other_purpose_tokens_cannot_confirm(org: Organization, purpose: str) -> None:
    transfer, raw = _pending_with_token(org, purpose=purpose)
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer(raw)
    assert exc.value.code == "invalid_token"
    transfer.refresh_from_db()
    assert transfer.status == Status.PENDING_CONFIRMATION
    # Control: the same transfer confirms with a confirm-purpose token.
    flow.confirm_transfer(OwnershipTransferToken.issue(transfer, Purpose.CONFIRM, timedelta(hours=1)))
    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED


def test_unknown_token_is_refused(org: Organization) -> None:
    with pytest.raises(OwnershipTransferError) as exc:
        flow.confirm_transfer("nope")
    assert exc.value.code == "invalid_token"


# ---------------------------------------------------------------- lock order: transfer row before token row


def _lock_statements(queries: list[dict[str, str]]) -> list[str]:
    return [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]]


def _assert_transfer_locked_before_token(queries: list[dict[str, str]]) -> None:
    locks = _lock_statements(queries)
    transfer_at = next(
        i for i, sql in enumerate(locks) if '"events_organizationownershiptransfer"' in sql.split("FROM")[1][:60]
    )
    token_at = next(i for i, sql in enumerate(locks) if '"events_ownershiptransfertoken"' in sql.split("FROM")[1][:60])
    assert transfer_at < token_at, locks


def test_confirm_locks_transfer_before_token(org: Organization) -> None:
    _transfer, raw = _pending_with_token(org)
    with CaptureQueriesContext(connection) as ctx:
        flow.confirm_transfer(raw)
    _assert_transfer_locked_before_token(ctx.captured_queries)


def test_cancel_by_token_locks_transfer_before_token(org: Organization) -> None:
    _transfer, raw = _pending_with_token(org, Purpose.CANCEL)
    with CaptureQueriesContext(connection) as ctx:
        flow.cancel_by_token(raw)
    _assert_transfer_locked_before_token(ctx.captured_queries)
