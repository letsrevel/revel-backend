"""Organization ownership transfer (#1668).

Two ways in, one way to change the owner (``apply_ownership_change``):

- ``transfer_ownership_now``: a platform administrator moves the organization at once, from the Django admin. It is
  not behind ``FEATURE_ORGANIZATION_TRANSFER`` and, by owner decision, the recipient may already own an organization.
- The owner-driven flow (start, confirm, offer, accept, 48h cooling-off, completion) lives in
  ``ownership_transfer_flow`` and is behind the flag.

Lock order, as everywhere since #1669: user rows first (in primary-key order when there are two), then the
organization, then the transfer row.
"""

from uuid import UUID

import structlog
from celery import current_app
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import Referral, RevelUser
from common.email_backend import erased_placeholder_email
from events.exceptions import OwnershipTransferErrorCode as Code
from events.models import (
    OPEN_TRANSFER_STATUSES,
    Organization,
    OrganizationOwnershipTransfer,
    OrganizationStaff,
    OrganizationToken,
    OwnershipTransferStatus,
)
from events.service import name_check, permission_snapshot
from events.utils import membership_access
from events.utils.blacklist import get_hard_blacklisted_user_ids

logger = structlog.get_logger(__name__)

Role = OrganizationOwnershipTransfer.PreviousOwnerRole
Ended = OrganizationOwnershipTransfer.EndedReason


class OwnershipTransferError(Exception):
    """A transfer step is refused. ``code`` is stable for the frontend; the message is translated."""

    def __init__(self, code: Code, message: str) -> None:
        """Keep the refusal code next to the translated message."""
        super().__init__(message)
        self.code = code


def lock_users(*users: RevelUser) -> dict[UUID, RevelUser]:
    """Lock the user rows in primary-key order (two transfers between the same people cannot deadlock)."""
    ids = sorted({u.pk for u in users}, key=str)
    locked = {u.pk: u for u in RevelUser.objects.select_for_update(no_key=True).filter(pk__in=ids).order_by("pk")}
    return locked


def is_banned_by(organization: Organization, user: RevelUser) -> bool:
    """BANNED member or hard-blacklisted by the organization."""
    return (
        membership_access.banned_memberships().filter(organization_id=organization.pk, user_id=user.pk).exists()
        or get_hard_blacklisted_user_ids(organization.pk).filter(pk=user.pk).exists()
    )


def check_recipient(recipient: RevelUser, organization: Organization, *, allow_other_org: bool) -> None:
    """Refuse a recipient who cannot become the owner. Call it with the recipient's row locked.

    Raises:
        OwnershipTransferError: ``cannot_own`` (deleting, erased, inactive, guest, or already an owner when
            ``allow_other_org`` is False), ``already_owner`` or ``banned``.
    """
    if recipient.pk == organization.owner_id:
        raise OwnershipTransferError(Code.ALREADY_OWNER, str(_("This person already owns the organization.")))
    if recipient.erased_at is not None or recipient.deletion_requested_at is not None:
        raise OwnershipTransferError(Code.CANNOT_OWN, str(_("This account is being deleted.")))
    if not recipient.is_active or recipient.guest:
        raise OwnershipTransferError(Code.CANNOT_OWN, str(_("This account cannot own an organization.")))
    if (
        not allow_other_org
        and not recipient.is_superuser
        and Organization.objects.filter(owner_id=recipient.pk).exists()
    ):
        raise OwnershipTransferError(Code.CANNOT_OWN, str(_("This person already owns an organization.")))
    if is_banned_by(organization, recipient):
        raise OwnershipTransferError(Code.BANNED, str(_("This person is banned by the organization.")))


def _pin_referral(organization: Organization, previous_owner_id: UUID) -> None:
    """Pin the referral before the owner changes: payouts stay with the original referrer (#1669).

    Only the first transfer pins, and only from the creator. After an earlier completed transfer the previous owner
    is not the creator, so a null pin stays null.
    """
    if (
        organization.referral_id is None
        and not organization.ownership_transfers.filter(status=OwnershipTransferStatus.COMPLETED).exists()
    ):
        organization.referral_id = (
            Referral.objects.filter(referred_user_id=previous_owner_id).values_list("id", flat=True).first()
        )


def apply_ownership_change(
    transfer: OrganizationOwnershipTransfer, organization: Organization, recipient: RevelUser
) -> None:
    """Make ``recipient`` the owner. All rows (users, organization, transfer) are locked by the caller."""
    previous_owner_id = organization.owner_id
    _pin_referral(organization, previous_owner_id)
    organization.owner = recipient
    organization.save(update_fields=["owner", "referral", "updated_at"])
    # The new owner reviews each webhook destination first: the old owner chose where the event data goes.
    from webhooks.service.org_destinations import disable_for_ownership_transfer  # webhooks imports events models

    disable_for_ownership_transfer(organization)

    # The owner holds every right as owner; a staff row would only shadow it.
    OrganizationStaff.objects.filter(organization=organization, user=recipient).delete()
    # The previous owner starts clean: any old staff row (with its own permissions) goes, STAY_STAFF gets a new one.
    OrganizationStaff.objects.filter(organization=organization, user_id=previous_owner_id).delete()
    if transfer.previous_owner_role == Role.STAY_STAFF:
        staff = OrganizationStaff(organization=organization, user_id=previous_owner_id)
        staff.skip_promotion_notice = True  # the transfer notice tells them; no "promoted to staff" notification
        staff.save()

    now = timezone.now()
    # The new owner did not issue the staff-granting links; they stop working.
    OrganizationToken.objects.filter(organization=organization, grants_staff_status=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    ).update(expires_at=now)
    transfer.status = OwnershipTransferStatus.COMPLETED
    transfer.to_user = recipient
    transfer.completed_at = now
    transfer.ended_at = now
    transfer.pinned_referral_id = organization.referral_id
    transfer.save()

    permission_snapshot.invalidate_my_permissions(previous_owner_id, recipient.pk)
    name_check.queue_auto_link_for_user(recipient, organization)  # the owner needs no name check
    transfer_id, org_id = str(transfer.pk), str(organization.pk)
    if transfer.disconnect_integrations:

        def disconnect_integrations_after_commit() -> None:
            send_integration_disconnect(transfer_id)

        transaction.on_commit(disconnect_integrations_after_commit, robust=True)
    notice_after_commit(transfer, "completed")
    logger.info("ownership_transfer_completed", transfer_id=transfer_id, organization_id=org_id)


def send_integration_disconnect(transfer_id: str) -> None:
    """Queue the integrations cleanup of a completed transfer.

    The beat sweep calls this too, so a lost send is sent again. By task name: events does not import integrations.
    """
    current_app.send_task("integrations.disconnect_after_ownership_transfer", args=[transfer_id])


def notice_after_commit(transfer: OrganizationOwnershipTransfer, kind: str) -> None:
    """Queue the ``kind`` notice of ``transfer`` once the surrounding transaction commits."""
    transfer_id = str(transfer.pk)

    def send_ownership_transfer_notice_after_commit() -> None:
        from events.tasks.ownership_transfer import send_ownership_transfer_notice

        send_ownership_transfer_notice.delay(transfer_id, kind)

    transaction.on_commit(send_ownership_transfer_notice_after_commit, robust=True)


def end_transfer(transfer: OrganizationOwnershipTransfer, status: str, reason: str, by: RevelUser | None) -> None:
    """Close an open transfer (the caller holds its row lock) and tell the parties."""
    transfer.status = status
    transfer.ended_at = timezone.now()
    transfer.ended_reason = reason
    transfer.ended_by = by
    transfer.save(update_fields=["status", "ended_at", "ended_reason", "ended_by", "updated_at"])
    notice_after_commit(transfer, "expired" if status == OwnershipTransferStatus.EXPIRED else "cancelled")
    logger.info("ownership_transfer_ended", transfer_id=str(transfer.pk), status=status, reason=reason)


def _end_open_transfers(organization: Organization, reason: str, by: RevelUser | None) -> None:
    """Close the organization's open transfer (if any); its links stop working because the row is no longer open."""
    for transfer in OrganizationOwnershipTransfer.objects.select_for_update().filter(
        organization=organization, status__in=OPEN_TRANSFER_STATUSES
    ):
        end_transfer(transfer, OwnershipTransferStatus.CANCELLED, reason, by)


def erase_transfer_emails(user: RevelUser, addresses: set[str]) -> None:
    """Replace the addresses of an erased account on its transfer rows with the placeholder address of the row.

    A side of a row matches by the account link, or, when that side has no account link, by one of the
    ``addresses`` that the account proved (verified current address, recorded past addresses). An address that
    another account holds now is skipped: the row can be that person's (same rule as the referral erasure).
    An open row whose recipient address is blanked can no longer be accepted, so it is cancelled first.
    Call it before the account row is deleted, because the delete nulls the links.
    """
    proven = {a.lower() for a in addresses if a}
    taken = set(
        RevelUser.objects.annotate(email_lower=Lower("email"))
        .filter(email_lower__in=proven)
        .exclude(pk=user.pk)
        .values_list("email_lower", flat=True)
    )
    free = proven - taken
    rows = (
        OrganizationOwnershipTransfer.objects.select_for_update()
        .annotate(from_email_lower=Lower("from_user_email"))
        .filter(
            Q(from_user=user)
            | Q(to_user=user)
            | Q(recipient_email__in=free, to_user__isnull=True)
            | Q(from_email_lower__in=free, from_user__isnull=True)
        )
        .order_by("pk")
    )
    for row in rows:
        placeholder = erased_placeholder_email(row.pk.hex)
        changes: dict[str, str] = {}
        if row.from_user_id == user.pk or (row.from_user_id is None and row.from_user_email.lower() in free):
            changes["from_user_email"] = placeholder
        if row.to_user_id == user.pk or (row.to_user_id is None and row.recipient_email.lower() in free):
            changes["recipient_email"] = placeholder
        if "recipient_email" in changes and row.status in OPEN_TRANSFER_STATUSES:
            end_transfer(row, OwnershipTransferStatus.CANCELLED, Ended.ACCOUNT_DELETED, None)
        if changes:
            OrganizationOwnershipTransfer.objects.filter(pk=row.pk).update(**changes)


@transaction.atomic
def transfer_ownership_now(
    *,
    admin: RevelUser,
    organization: Organization,
    recipient: RevelUser,
    previous_owner_role: str,
    disconnect_integrations: bool,
    reason: str,
) -> OrganizationOwnershipTransfer:
    """Move the organization to ``recipient`` at once (platform administrators, Django admin).

    No offer and no cooling-off. Not behind the feature flag. The recipient may already own another organization.
    Every other recipient check applies. Integrations are disconnected when asked, and always when the previous
    owner leaves (they connected them).

    Raises:
        OwnershipTransferError: The admin is not a superuser, the reason is empty, or a recipient check fails.
    """
    if not admin.is_superuser:
        raise OwnershipTransferError(Code.FORBIDDEN, str(_("Only platform administrators can do this.")))
    reason = reason.strip()
    if not reason:
        raise OwnershipTransferError(Code.REASON_REQUIRED, str(_("Give a reason for the transfer.")))

    current = Organization.objects.only("owner_id").get(pk=organization.pk)
    locked = lock_users(recipient, RevelUser(pk=current.owner_id))
    organization = Organization.objects.select_for_update().get(pk=organization.pk)
    if organization.owner_id != current.owner_id:
        # The owner changed between the read and the lock; the caller can retry against the new owner.
        raise OwnershipTransferError(Code.OWNER_CHANGED, str(_("The owner changed meanwhile. Try again.")))
    if recipient.pk not in locked:  # hard-deleted after the form resolved it (the owner row is PROTECTed)
        raise OwnershipTransferError(Code.CANNOT_OWN, str(_("This account is being deleted.")))
    recipient = locked[recipient.pk]
    previous_owner = locked[organization.owner_id]
    check_recipient(recipient, organization, allow_other_org=True)

    _end_open_transfers(organization, Ended.SUPERSEDED, admin)
    transfer = OrganizationOwnershipTransfer.objects.create(
        organization=organization,
        status=OwnershipTransferStatus.ACCEPTED,  # open for an instant; completed below in the same transaction
        from_user=previous_owner,
        from_user_email=previous_owner.email,
        recipient_email=recipient.email.lower(),
        to_user=recipient,
        previous_owner_role=previous_owner_role,
        disconnect_integrations=disconnect_integrations or previous_owner_role == Role.LEAVE,
        initiated_by=admin,
        admin_reason=reason,
        accepted_at=timezone.now(),
    )
    apply_ownership_change(transfer, organization, recipient)
    logger.info("ownership_transfer_admin", transfer_id=str(transfer.pk), admin_id=str(admin.pk))
    return transfer
