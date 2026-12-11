"""Owner-driven organization ownership transfer (#1668), behind ``FEATURE_ORGANIZATION_TRANSFER``.

pending_confirmation -(owner's link)-> offered -(recipient accepts)-> accepted -(48h, beat task)-> completed.
Any open state can end as cancelled; unconfirmed or unanswered ones expire; a completion whose re-check fails ends
as failed. Links carry single-use random tokens; only their sha256 is stored (``OwnershipTransferToken``).

Password and TOTP checks run before any ``transaction.atomic`` block: their failure bookkeeping must survive the
refusal. Lock order: user rows, then the organization, then the transfer row.
"""

from datetime import datetime, timedelta
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from accounts.service import totp as totp_service
from accounts.service.email_change_revert import has_live_email_revert
from accounts.service.security_recency import changed_security_recently
from accounts.service.totp_settings import check_password_budgeted
from events.exceptions import OwnershipTransferErrorCode as Code
from events.models import (
    OPEN_TRANSFER_STATUSES,
    Organization,
    OrganizationOwnershipTransfer,
    OwnershipTransferStatus,
    OwnershipTransferToken,
    hash_transfer_token,
    pending_integration_disconnects,
)
from events.service.organization_service.ownership_transfer import (
    OwnershipTransferError,
    apply_ownership_change,
    check_recipient,
    end_transfer,
    lock_users,
    notice_after_commit,
    send_integration_disconnect,
)

logger = structlog.get_logger(__name__)

Status = OwnershipTransferStatus
Purpose = OwnershipTransferToken.Purpose
Role = OrganizationOwnershipTransfer.PreviousOwnerRole
Ended = OrganizationOwnershipTransfer.EndedReason

CONFIRM_LIFETIME = timedelta(hours=24)
OFFER_LIFETIME = timedelta(days=7)
COOLING_OFF = timedelta(hours=48)
# The acceptance notice is the previous owner's only warning during the cooling-off: completion waits for it.
ACCEPTED_NOTICE_LATE = timedelta(hours=1)  # a later warning restarts the cooling-off from its delivery
ACCEPTED_NOTICE_RESEND_AFTER = timedelta(minutes=15)  # after the task's own retries
ACCEPTED_NOTICE_RESEND_EVERY = timedelta(hours=1)
ACCEPTED_NOTICE_GIVE_UP = timedelta(hours=24)


def require_feature() -> None:
    """Answer 404 while the owner-driven transfer is switched off."""
    if not settings.FEATURE_ORGANIZATION_TRANSFER:
        raise HttpError(404, str(_("Not found.")))


def _invalid_link() -> OwnershipTransferError:
    return OwnershipTransferError(Code.INVALID_TOKEN, str(_("This link is not valid any more.")))


def _check_reauth(user: RevelUser, password: str | None, otp: str | None) -> None:
    """Password (budgeted) and, when two-factor authentication is on, a TOTP code. Call outside ``atomic``."""
    if password is not None:
        if not (user.password and user.has_usable_password()):
            raise OwnershipTransferError(
                Code.PASSWORD_REQUIRED, str(_("Set a password before you transfer ownership."))
            )
        try:
            check_password_budgeted(user, password)
        except HttpError as wrong:
            if wrong.status_code != 400:
                raise
            raise OwnershipTransferError(Code.INVALID_PASSWORD, str(_("Incorrect password."))) from wrong
    if user.totp_active and not (otp and totp_service.verify_totp(user, otp, reason="ownership_transfer")):
        raise OwnershipTransferError(Code.INVALID_OTP, str(_("The two-factor code is not valid.")))


def _check_account_settled(user: RevelUser) -> None:
    """Refuse within 48 hours of a credential change, and while an email change can still be undone."""
    if changed_security_recently(user) or has_live_email_revert(user):
        raise OwnershipTransferError(
            Code.RECENTLY_CHANGED,
            str(
                _(
                    "Your sign-in details changed recently. You can continue 48 hours after the change, "
                    "when the link to undo an email change has also expired."
                )
            ),
        )


def _expire_stale(organization: Organization) -> None:
    """Expire the organization's unconfirmed or unanswered transfer whose link ran out (the beat task may lag)."""
    for transfer in OrganizationOwnershipTransfer.objects.select_for_update().filter(
        organization=organization,
        status__in=(Status.PENDING_CONFIRMATION, Status.OFFERED),
        expires_at__lte=timezone.now(),
    ):
        end_transfer(transfer, Status.EXPIRED, Ended.EXPIRED, None)


def _take_token(raw: str, purposes: tuple[str, ...], *, burn: bool) -> OwnershipTransferToken:
    """Lock a live token row (unused, not expired) and optionally mark it used."""
    token = (
        OwnershipTransferToken.objects.select_for_update()
        .filter(
            token_hash=hash_transfer_token(raw),
            purpose__in=purposes,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .first()
    )
    if token is None:
        raise _invalid_link()
    if burn:
        token.used_at = timezone.now()
        token.save(update_fields=["used_at"])
    return token


def _lock_transfer_of_link(raw: str, purposes: tuple[str, ...]) -> OrganizationOwnershipTransfer:
    """Lock the transfer row of a live link. The caller then takes the token (lock order: transfer, then token)."""
    transfer_id = (
        OwnershipTransferToken.objects.filter(
            token_hash=hash_transfer_token(raw),
            purpose__in=purposes,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .values_list("transfer_id", flat=True)
        .first()
    )
    if transfer_id is None:
        raise _invalid_link()
    return OrganizationOwnershipTransfer.objects.select_for_update().get(pk=transfer_id)


def start_transfer(
    owner: RevelUser,
    organization: Organization,
    *,
    recipient_email: str,
    recipient_email_confirm: str,
    previous_owner_role: str,
    password: str,
    otp: str | None,
    acknowledge: bool,
) -> OrganizationOwnershipTransfer:
    """Start a transfer; the owner confirms it from a link sent to their own address.

    Raises:
        HttpError: 404 while the feature is off.
        OwnershipTransferError: see the codes in the raises below and in ``_check_reauth``.
        PasswordLockedError, TOTPLockedError: too many wrong passwords or codes.
    """
    require_feature()
    if not acknowledge:
        raise OwnershipTransferError(
            Code.ACKNOWLEDGEMENT_REQUIRED, str(_("Confirm that you read what stays with the organization."))
        )
    email = recipient_email.strip().lower()
    if email != recipient_email_confirm.strip().lower():
        raise OwnershipTransferError(Code.EMAIL_MISMATCH, str(_("The two email addresses are not the same.")))
    if email == owner.email.lower():
        raise OwnershipTransferError(Code.ALREADY_OWNER, str(_("You already own this organization.")))
    _check_reauth(owner, password, otp)
    return _start_locked(owner, organization, email, previous_owner_role)


@transaction.atomic
def _start_locked(
    owner: RevelUser, organization: Organization, email: str, previous_owner_role: str
) -> OrganizationOwnershipTransfer:
    owner = RevelUser.objects.select_for_update(no_key=True).get(pk=owner.pk)
    _check_account_settled(owner)
    organization = get_object_or_404(Organization.objects.select_for_update(), pk=organization.pk)
    if organization.owner_id != owner.pk:
        raise OwnershipTransferError(Code.FORBIDDEN, str(_("Only the owner can transfer the organization.")))
    _expire_stale(organization)
    if OrganizationOwnershipTransfer.objects.filter(
        organization=organization, status__in=OPEN_TRANSFER_STATUSES
    ).exists():
        raise OwnershipTransferError(Code.ALREADY_OPEN, str(_("A transfer of this organization is already open.")))
    now = timezone.now()
    transfer = OrganizationOwnershipTransfer.objects.create(
        organization=organization,
        status=Status.PENDING_CONFIRMATION,
        from_user=owner,
        from_user_email=owner.email,
        recipient_email=email,
        previous_owner_role=previous_owner_role,
        disconnect_integrations=previous_owner_role == Role.LEAVE,
        owner_acknowledged_at=now,
        expires_at=now + CONFIRM_LIFETIME,
    )
    notice_after_commit(transfer, "confirm")  # the task issues the link token (never a task argument)
    notice_after_commit(transfer, "started")
    logger.info("ownership_transfer_started", transfer_id=str(transfer.pk))
    return transfer


def _past_deadline(transfer: OrganizationOwnershipTransfer, now: datetime) -> bool:
    """True when the step's deadline has passed, even if the expiry sweep has not run yet."""
    return transfer.expires_at is not None and transfer.expires_at <= now


@transaction.atomic
def confirm_transfer(raw_token: str) -> OrganizationOwnershipTransfer:
    """The owner confirms from their mailbox: the offer goes to the recipient."""
    require_feature()
    transfer = _lock_transfer_of_link(raw_token, (Purpose.CONFIRM,))
    _take_token(raw_token, (Purpose.CONFIRM,), burn=True)
    now = timezone.now()
    if transfer.status != Status.PENDING_CONFIRMATION or _past_deadline(transfer, now):
        raise _invalid_link()
    transfer.status = Status.OFFERED
    transfer.confirmed_at = transfer.offered_at = now
    transfer.expires_at = now + OFFER_LIFETIME
    transfer.save(update_fields=["status", "confirmed_at", "offered_at", "expires_at", "updated_at"])
    notice_after_commit(transfer, "offer")
    notice_after_commit(transfer, "offered")
    return transfer


def preview_offer(raw_token: str) -> OrganizationOwnershipTransfer:
    """What the offer link shows before the recipient signs in. Does not use the token up."""
    require_feature()
    token = (
        OwnershipTransferToken.objects.select_related("transfer__organization", "transfer__from_user")
        .filter(
            token_hash=hash_transfer_token(raw_token),
            purpose=Purpose.OFFER,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
            transfer__status=Status.OFFERED,
        )
        .first()
    )
    if token is None:
        raise _invalid_link()
    return token.transfer


def accept_offer(
    user: RevelUser, raw_token: str, *, otp: str | None, acknowledge: bool, disconnect_integrations: bool
) -> OrganizationOwnershipTransfer:
    """The recipient accepts; the transfer completes after the cooling-off period.

    Only an account whose verified email is exactly the offered address can accept. An account created from the
    offer link has no rights in the organization until this succeeds.
    """
    require_feature()
    if not acknowledge:
        raise OwnershipTransferError(
            Code.ACKNOWLEDGEMENT_REQUIRED, str(_("Confirm that you read what stays with the organization."))
        )
    _check_reauth(user, None, otp)
    return _accept_locked(user, raw_token, disconnect_integrations)


@transaction.atomic
def _accept_locked(user: RevelUser, raw_token: str, disconnect_integrations: bool) -> OrganizationOwnershipTransfer:
    transfer_id = (
        OwnershipTransferToken.objects.filter(
            token_hash=hash_transfer_token(raw_token),
            purpose=Purpose.OFFER,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .values_list("transfer_id", flat=True)
        .first()
    )
    if transfer_id is None:
        raise _invalid_link()
    org_id = (
        OrganizationOwnershipTransfer.objects.filter(pk=transfer_id).values_list("organization_id", flat=True).first()
    )
    if org_id is None:
        raise _invalid_link()
    locked_user = RevelUser.objects.select_for_update(no_key=True).filter(pk=user.pk).first()
    if locked_user is None:  # the account was deleted after the request signed in (#1701)
        raise HttpError(403, str(_("This account is being deleted.")))
    user = locked_user
    # The organization can be deleted meanwhile (the Django admin), and the transfer with it: the link is dead (#1701).
    organization = Organization.objects.select_for_update().filter(pk=org_id).first()
    transfer = OrganizationOwnershipTransfer.objects.select_for_update().filter(pk=transfer_id).first()
    if organization is None or transfer is None:
        raise _invalid_link()
    if transfer.status != Status.OFFERED or _past_deadline(transfer, timezone.now()):
        raise _invalid_link()
    if not user.email_verified or user.email.lower() != transfer.recipient_email:
        raise OwnershipTransferError(
            Code.EMAIL_MISMATCH, str(_("Sign in with the verified account of the address that got the offer."))
        )
    _check_account_settled(user)
    check_recipient(user, organization, allow_other_org=False)
    _take_token(raw_token, (Purpose.OFFER,), burn=True)
    now = timezone.now()
    transfer.status = Status.ACCEPTED
    transfer.to_user = user
    transfer.accepted_at = transfer.recipient_acknowledged_at = now
    transfer.completes_at = now + COOLING_OFF
    transfer.disconnect_integrations = disconnect_integrations or transfer.previous_owner_role == Role.LEAVE
    transfer.save()
    notice_after_commit(transfer, "accepted")
    logger.info("ownership_transfer_accepted", transfer_id=str(transfer.pk))
    return transfer


@transaction.atomic
def cancel_by_token(raw_token: str) -> None:
    """Cancel from a notice link (any party) or decline from the offer link."""
    require_feature()
    purposes = (Purpose.CANCEL, Purpose.OFFER)
    transfer = _lock_transfer_of_link(raw_token, purposes)
    token = _take_token(raw_token, purposes, burn=True)
    if not transfer.is_open:
        raise _invalid_link()
    end_transfer(transfer, Status.CANCELLED, Ended.RECIPIENT if token.purpose == Purpose.OFFER else Ended.LINK, None)


@transaction.atomic
def cancel_by_owner(owner: RevelUser, organization: Organization) -> None:
    """The owner cancels the organization's open transfer."""
    require_feature()
    transfer = (
        OrganizationOwnershipTransfer.objects.select_for_update()
        .filter(organization=organization, from_user=owner, status__in=OPEN_TRANSFER_STATUSES)
        .first()
    )
    if transfer is None:
        raise HttpError(404, str(_("There is no open transfer.")))
    end_transfer(transfer, Status.CANCELLED, Ended.OWNER, owner)


def _incoming(user: RevelUser) -> QuerySet[OrganizationOwnershipTransfer]:
    mine = Q(to_user=user, status=Status.ACCEPTED)
    if user.email_verified:
        mine |= Q(recipient_email=user.email.lower(), status=Status.OFFERED)
    return OrganizationOwnershipTransfer.objects.filter(mine)


@transaction.atomic
def cancel_by_recipient(user: RevelUser, transfer_id: UUID) -> None:
    """The recipient declines an offer or cancels during the cooling-off period."""
    require_feature()
    transfer = _incoming(user).select_for_update().filter(pk=transfer_id).first()
    if transfer is None:
        raise HttpError(404, str(_("There is no open transfer.")))
    end_transfer(transfer, Status.CANCELLED, Ended.RECIPIENT, user)


def list_incoming(user: RevelUser) -> QuerySet[OrganizationOwnershipTransfer]:
    """Open transfers offered to, or accepted by, the user."""
    require_feature()
    return _incoming(user).select_related("organization", "from_user")


def get_open_transfer(organization: Organization) -> OrganizationOwnershipTransfer:
    """The organization's open transfer, for its owner."""
    require_feature()
    transfer = (
        OrganizationOwnershipTransfer.objects.filter(organization=organization, status__in=OPEN_TRANSFER_STATUSES)
        .select_related("to_user")
        .first()
    )
    if transfer is None:
        raise HttpError(404, str(_("There is no open transfer.")))
    return transfer


def cancel_for_deleted_account(user: RevelUser) -> int:
    """Cancel every open transfer the account takes part in. Call it under the user's row lock (deletion).

    Not behind the flag: rows opened while it was on must not survive the account.
    """
    involved = Q(from_user=user) | Q(to_user=user)
    if user.email_verified:  # an unverified signup at the offered address must not cancel another person's offer
        involved |= Q(recipient_email=user.email.lower(), status=Status.OFFERED)
    transfers = list(
        OrganizationOwnershipTransfer.objects.select_for_update().filter(involved, status__in=OPEN_TRANSFER_STATUSES)
    )
    for transfer in transfers:
        end_transfer(transfer, Status.CANCELLED, Ended.ACCOUNT_DELETED, None)
    return len(transfers)


def complete_due_transfers() -> int:
    """Expire stale offers and complete the transfers whose cooling-off ended (beat task). Returns completions.

    The integrations cleanup sweep runs last and whatever the flag is: the admin transfer is not behind the flag.
    """
    now = timezone.now()
    try:
        return _expire_and_complete_due(now) if settings.FEATURE_ORGANIZATION_TRANSFER else 0
    finally:
        _resend_integration_disconnects(now)


def _expire_and_complete_due(now: datetime) -> int:
    """The flagged part of the beat task: expire unanswered steps, complete due transfers."""
    with transaction.atomic():
        for transfer in OrganizationOwnershipTransfer.objects.select_for_update(skip_locked=True).filter(
            status__in=(Status.PENDING_CONFIRMATION, Status.OFFERED), expires_at__lte=now
        ):
            end_transfer(transfer, Status.EXPIRED, Ended.EXPIRED, None)
    due = list(
        OrganizationOwnershipTransfer.objects.filter(
            status=Status.ACCEPTED, completes_at__lte=now, accepted_notice_sent_at__isnull=False
        ).values_list("pk", flat=True)
    )
    completed = 0
    for pk in due:
        try:
            completed += _complete_one(pk)
        except Exception:  # one bad row must not stall the others; its own transaction rolled back
            logger.exception("ownership_transfer_completion_failed", transfer_id=str(pk))
    _resend_accepted_notices(now)
    return completed


def warning_restarts_cooling_off(transfer: OrganizationOwnershipTransfer, now: datetime) -> bool:
    """A warning delivered ``now`` restarts the cooling-off: it is late, or the beat task gave up on it."""
    late = transfer.accepted_at is None or now - transfer.accepted_at > ACCEPTED_NOTICE_LATE
    return late or transfer.completes_at is None


def stamp_accepted_notice(transfer_id: str, now: datetime, shown_end: datetime | None = None) -> None:
    """Record that the acceptance notice reached the previous owner.

    ``now`` is when the notice task rendered the email. A warning later than ``ACCEPTED_NOTICE_LATE`` (or after the
    beat task gave up) restarts the cooling-off from it, so the date in the email is the stored one.

    ``shown_end`` is the end date the email showed. When an overlapping run stamped first, the stored end moves to
    ``shown_end`` if that is later (never earlier), so no email promises more time than completion gives.
    """
    with transaction.atomic():
        transfer = (
            OrganizationOwnershipTransfer.objects.select_for_update()
            .filter(pk=transfer_id, status=Status.ACCEPTED)
            .first()
        )
        if transfer is None:
            return
        if transfer.accepted_notice_sent_at is not None:
            if shown_end is not None and transfer.completes_at is not None and shown_end > transfer.completes_at:
                transfer.completes_at = shown_end
                transfer.save(update_fields=["completes_at", "updated_at"])
            return
        transfer.accepted_notice_sent_at = now
        fields = ["accepted_notice_sent_at", "updated_at"]
        if warning_restarts_cooling_off(transfer, now):
            transfer.completes_at = now + COOLING_OFF
            fields.append("completes_at")
        transfer.save(update_fields=fields)


def _resend_accepted_notices(now: datetime) -> None:
    """Send the acceptance notice again while it has not reached the previous owner; give up after a day.

    Giving up clears ``completes_at``: the transfer stays accepted and does not complete until someone acts. Either
    side can cancel it, or a platform admin acts on the error log. A delivery after that restarts the cooling-off.
    """
    from events.tasks.ownership_transfer import send_ownership_transfer_notice

    unsent = OrganizationOwnershipTransfer.objects.filter(
        status=Status.ACCEPTED,
        accepted_notice_sent_at__isnull=True,
        completes_at__isnull=False,
        accepted_at__lte=now - ACCEPTED_NOTICE_RESEND_AFTER,
    )
    for transfer in unsent:
        if transfer.accepted_at is not None and transfer.accepted_at <= now - ACCEPTED_NOTICE_GIVE_UP:
            OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk, accepted_notice_sent_at__isnull=True).update(
                completes_at=None, updated_at=now
            )
            logger.error("ownership_transfer_accepted_notice_undelivered", transfer_id=str(transfer.pk))
            continue
        # At most one resend an hour per transfer (cache.add is atomic): a resend still retrying is not doubled.
        key = f"ownership_transfer:accepted_resend:{transfer.pk}"
        if not cache.add(key, 1, int(ACCEPTED_NOTICE_RESEND_EVERY.total_seconds())):
            continue
        try:
            # The whole audience: the task sends to the previous owner first and to the others only once that worked.
            send_ownership_transfer_notice.delay(str(transfer.pk), "accepted")
        except Exception:  # broker down: free the slot for the next run, go on with the other transfers
            # ponytail: a publish that reached the broker but timed out may send the warning twice; harmless.
            cache.delete(key)
            logger.exception("ownership_transfer_accepted_notice_resend_failed", transfer_id=str(transfer.pk))


INTEGRATION_DISCONNECT_GRACE = timedelta(minutes=5)
INTEGRATION_DISCONNECT_BATCH = 100


def _resend_integration_disconnects(now: datetime) -> None:
    """Send the cleanup task again for completed transfers whose first send did not finish (lost dispatch)."""
    stale = pending_integration_disconnects().filter(completed_at__lte=now - INTEGRATION_DISCONNECT_GRACE)
    for pk in stale.values_list("pk", flat=True)[:INTEGRATION_DISCONNECT_BATCH]:
        send_integration_disconnect(str(pk))


@transaction.atomic
def _complete_one(transfer_id: UUID) -> bool:
    """Re-check everything under the locks, then change the owner; a failed check ends the transfer as failed."""
    snapshot = OrganizationOwnershipTransfer.objects.select_related("organization").get(pk=transfer_id)
    to_lock = [RevelUser(pk=snapshot.organization.owner_id)]
    if snapshot.to_user_id is not None:
        to_lock.append(RevelUser(pk=snapshot.to_user_id))
    locked = lock_users(*to_lock)
    organization = Organization.objects.select_for_update().get(pk=snapshot.organization_id)
    transfer = OrganizationOwnershipTransfer.objects.select_for_update().get(pk=transfer_id)
    if (
        transfer.status != Status.ACCEPTED
        or transfer.completes_at is None
        or transfer.completes_at > timezone.now()
        or transfer.accepted_notice_sent_at is None
    ):
        return False
    to_user_id = transfer.to_user_id
    recipient = locked.get(to_user_id) if to_user_id is not None else None
    try:
        if recipient is None:
            # The recipient's account is gone (the link to it was set to NULL on deletion).
            raise OwnershipTransferError(Code.RECIPIENT_GONE, "")
        if organization.owner_id != transfer.from_user_id:
            raise OwnershipTransferError(Code.OWNER_CHANGED, "")
        if not recipient.email_verified or recipient.email.lower() != transfer.recipient_email:
            raise OwnershipTransferError(Code.EMAIL_CHANGED, "")
        check_recipient(recipient, organization, allow_other_org=False)
    except OwnershipTransferError as refused:
        transfer.status = Status.FAILED
        transfer.ended_at = timezone.now()
        transfer.ended_reason = Ended.RECHECK_FAILED
        transfer.failure_code = refused.code
        transfer.save(update_fields=["status", "ended_at", "ended_reason", "failure_code", "updated_at"])
        notice_after_commit(transfer, "failed")
        logger.warning("ownership_transfer_failed", transfer_id=str(transfer.pk), code=refused.code)
        return False
    apply_ownership_change(transfer, organization, recipient)
    return True
