"""Staff-facing writes on the membership register (#1319).

The register is a legal log. Records linked to a live access row (``OrganizationMember``) are owned by
the mirror in :mod:`events.service.member_register_service`; these functions refuse edits that would
fight it and route the rest through the access row.
"""

import typing as t
from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipRecordEndedReason,
    MembershipSubscription,
    MembershipTier,
    Organization,
    OrganizationMember,
)
from events.service import member_register_subscriptions

END_REASONS = (MembershipRecord.EndedReason.CANCELLED, MembershipRecord.EndedReason.REMOVED)


def _live_access_row(record: MembershipRecord, *, subscriptions_locked: bool = False) -> OrganizationMember | None:
    """The ACTIVE/PAUSED access row backing an open linked STANDARD record, if any.

    The member row is locked whatever its status, so a concurrent status change cannot slip in between
    this check and the caller's write. Callers lock it before the record: the mirror's member -> record order.
    The user's live subscriptions are locked before the member (subscription -> member), because the callers
    go on to ``update_member``, which takes that order too. ``subscriptions_locked`` says the caller already holds
    those locks (it locked them in one statement with its own), so they are not locked again.
    """
    if record.user_id is None or record.kind != MembershipRecord.Kind.STANDARD or record.valid_until is not None:
        return None
    from events.service import organization_service  # lazy: avoid import cycle

    if not subscriptions_locked:
        organization_service.lock_live_subscriptions(record.user_id, record.organization_id)
    member = (
        OrganizationMember.objects.select_for_update(of=("self",))
        .select_related("user", "organization", "tier")
        .filter(organization_id=record.organization_id, user_id=record.user_id)
        .first()
    )
    Status = OrganizationMember.MembershipStatus
    if member is None or member.status not in (Status.ACTIVE, Status.PAUSED):
        return None
    return member


def _check_range(valid_from: datetime, valid_until: datetime | None) -> None:
    if valid_until is not None and valid_until < valid_from:
        raise HttpError(400, str(_("The end date cannot be before the start date.")))


def _resolve_tier(organization: Organization, tier_id: UUID) -> MembershipTier:
    return get_object_or_404(MembershipTier.objects.standard(), pk=tier_id, organization=organization)


def _lock(record: MembershipRecord) -> MembershipRecord:
    return get_object_or_404(
        MembershipRecord.objects.select_for_update(of=("self",)).select_related("tier"), pk=record.pk
    )


def _lock_with_subscriptions(record: MembershipRecord) -> tuple[MembershipRecord, list[MembershipSubscription] | None]:
    """Lock an account-less entry's subscriptions, then the entry (subscription before record, #1874).

    Returns the locked entry and the locked rows (None for a linked entry, whose rows are not locked here).
    """
    held = member_register_subscriptions.lock_record_subscriptions(record.pk) if record.user_id is None else None
    locked = _lock(record)
    if locked.user_id != record.user_id:  # the first decision (which rows to lock) was made on a stale owner
        raise HttpError(409, str(_("This register entry was just linked to an account; reload it and try again.")))
    return locked, held


def _lock_after_member_check(record: MembershipRecord) -> MembershipRecord:
    """Lock ``record`` after ``_live_access_row(record)`` ran on the caller's (unlocked) instance.

    A claim can link the record between that check and this lock, which makes the check stale (a live access
    row now backs it). Locking the member now would invert the member -> record order the mirror uses, so the
    operation is refused instead; the caller retries and sees the linked record.
    """
    locked = _lock(record)
    if locked.user_id != record.user_id:
        raise HttpError(409, str(_("This register entry was just linked to an account; reload it and try again.")))
    return locked


@transaction.atomic
def create_manual_record(
    organization: Organization,
    *,
    full_name: str,
    email: str | None,
    tier_id: UUID,
    valid_from: datetime,
    valid_until: datetime | None,
    created_by: RevelUser,
) -> MembershipRecord:
    """Add a STANDARD, account-less register entry by hand."""
    _check_range(valid_from, valid_until)
    tier = _resolve_tier(organization, tier_id)
    return MembershipRecord.objects.create(
        organization=organization,
        user=None,
        full_name=full_name,
        email=email or "",
        kind=MembershipRecord.Kind.STANDARD,
        tier=tier,
        tier_name=tier.name,
        valid_from=valid_from,
        valid_until=valid_until,
        ended_reason=None,
        source=MembershipRecord.Source.MANUAL,
        created_by=created_by,
    )


def _check_held_subscriptions(
    record: MembershipRecord, held: list[MembershipSubscription] | None, can_manage_subscriptions: bool, cancels: bool
) -> None:
    """After the record lock: answer 409 for a late row, then 403 when ``cancels`` a live row without the right.

    A creator that committed before the record lock is not in ``held``: 409 rather than taking it late.
    """
    if held is None:
        return
    member_register_subscriptions.reread_accountless(held, record.pk)
    if cancels:
        member_register_subscriptions.require_authority(
            member_register_subscriptions.accountless_rows_of(held, record.pk), can_manage_subscriptions
        )


def _apply_valid_until(
    record: MembershipRecord,
    new_until: datetime | None,
    *,
    linked_open: bool,
    live: MembershipSubscription | None = None,
) -> list[str]:
    """Set ``valid_until`` on ``record`` (guarding linked records); returns the changed field names."""
    if record.user_id is not None and new_until is None and record.valid_until is not None:
        raise HttpError(409, str(_("A linked membership cannot be reopened from the register.")))
    if linked_open and new_until is not None:
        raise HttpError(409, str(_("End a linked membership with the end action instead.")))
    changed = ["valid_until"]
    if new_until is None and record.ended_reason is not None:
        record.ended_reason = None
        changed.append("ended_reason")
    record.valid_until = new_until
    if record.user_id is None and new_until is not None:  # the entry's live subscription ends with it (#1874)
        member_register_subscriptions.cancel_entry_subscription(live, new_until, timezone.now())
    return changed


@transaction.atomic
def update_record(
    record: MembershipRecord, payload_data: dict[str, t.Any], *, can_manage_subscriptions: bool = False
) -> MembershipRecord:
    """Apply a partial update (``model_dump(exclude_unset=True)`` of the update schema).

    Records without a user are fully editable (a hand-corrected legal log). Setting ``valid_until`` on an
    account-less entry cancels its live subscription, which needs ``can_manage_subscriptions`` (checked on the
    locked rows; 403 otherwise). A subscription that committed after the subscription lock answers 409.
    """
    # ponytail: no overlap check against the person's other periods (e.g. a TIER_CHANGED successor);
    # staff corrections are trusted. Add one if overlapping periods start confusing "member on date X".
    record, held = _lock_with_subscriptions(record)
    _check_held_subscriptions(record, held, can_manage_subscriptions, payload_data.get("valid_until") is not None)
    linked_open = (
        record.user_id is not None and record.kind == MembershipRecord.Kind.STANDARD and record.valid_until is None
    )
    fields: list[str] = []

    if "tier_id" in payload_data and payload_data["tier_id"] != record.tier_id:
        if linked_open:
            raise HttpError(409, str(_("The tier of a linked membership is changed through member management.")))
        member_register_subscriptions.refuse_tier_edit_with_live_subscription(record)
        tier = _resolve_tier(record.organization, payload_data["tier_id"])
        record.tier, record.tier_name = tier, tier.name
        fields += ["tier", "tier_name"]
    if "full_name" in payload_data:
        record.full_name = payload_data["full_name"]
        fields.append("full_name")
    if "email" in payload_data:
        new_email = payload_data["email"] or ""
        if record.user_id is None and new_email.casefold() != record.email.casefold() and record.invite_token:
            # The link was mailed to the old address: kill it so only a fresh invite to the corrected one works.
            record.invite_token, record.invited_at = None, None
            fields += ["invite_token", "invited_at"]
        record.email = new_email
        fields.append("email")
    if "valid_from" in payload_data:
        if linked_open and payload_data["valid_from"] > timezone.now():
            raise HttpError(400, str(_("A linked membership cannot start in the future.")))
        record.valid_from = payload_data["valid_from"]
        fields.append("valid_from")
    if "valid_until" in payload_data:
        live = member_register_subscriptions.live_accountless_of(held or [], record.pk)
        fields += _apply_valid_until(record, payload_data["valid_until"], linked_open=linked_open, live=live)

    _check_range(record.valid_from, record.valid_until)
    if fields:
        record.save(update_fields=[*dict.fromkeys(fields), "updated_at"])
    return record


@transaction.atomic
def end_record(
    record: MembershipRecord,
    *,
    reason: MembershipRecordEndedReason,
    valid_until: datetime | None,
    can_manage_subscriptions: bool = False,
) -> MembershipRecord:
    """End a register entry; a linked live one is ended by cancelling the member.

    An account-less entry's live subscription is cancelled with it, which needs ``can_manage_subscriptions`` (403
    otherwise). A linked entry's subscription goes through the membership-loss cascade: no extra right.
    """
    if reason not in END_REASONS:
        raise HttpError(400, str(_("Reason must be 'cancelled' or 'removed'.")))
    member = _live_access_row(record)
    held: list[MembershipSubscription] | None = None
    if record.user_id is None:
        held = member_register_subscriptions.lock_record_subscriptions(record.pk)  # subscription before record (#1874)
    record = _lock_after_member_check(record)
    live: MembershipSubscription | None = None
    if held is not None:
        # A creator that committed before the record lock is not in ``held``: answer 409 rather than lock it late.
        member_register_subscriptions.reread_accountless(held, record.pk)
        member_register_subscriptions.require_authority(
            member_register_subscriptions.accountless_rows_of(held, record.pk), can_manage_subscriptions
        )
        live = member_register_subscriptions.live_accountless_of(held, record.pk)
    if record.valid_until is not None:
        raise HttpError(409, str(_("This membership has already ended.")))
    now = timezone.now()
    end = valid_until or now
    _check_range(record.valid_from, end)

    if member is not None:
        if end > now:
            raise HttpError(
                400,
                str(_("A linked membership cannot be ended in the future; end it now or change the member's status.")),
            )
        from events.service import organization_service  # lazy: avoid import cycle

        # The mirror compares state: ending only the record while the row stays ACTIVE/PAUSED would reopen it.
        organization_service.update_member(member, status=OrganizationMember.MembershipStatus.CANCELLED)
        record.refresh_from_db()
    record.valid_until = end
    record.ended_reason = reason
    record.save(update_fields=["valid_until", "ended_reason", "updated_at"])
    if record.user_id is None:
        member_register_subscriptions.cancel_entry_subscription(live, end, now)
    return record


@transaction.atomic
def delete_record(record: MembershipRecord) -> None:
    """Hard-delete a register entry, unless it is the open record of a live member."""
    # Subscription first (#1874): the entry's origin rows and the account's live rows, in one statement.
    held = member_register_subscriptions.lock_all_record_subscriptions(
        record.pk, record.user_id, record.organization_id
    )
    if _live_access_row(record, subscriptions_locked=True) is not None:
        raise HttpError(
            409, str(_("Remove the member from the organization before deleting their open register entry."))
        )
    locked = _lock_after_member_check(record)
    member_register_subscriptions.reread_accountless(held, locked.pk)  # a late row answers 409, never locked late
    if locked.absorbed_records.exists():
        # Deleting the survivor would SET_NULL ``merged_into`` and resurrect the absorbed entries as live ones.
        raise HttpError(409, str(_("Unlink the entries merged into this one before deleting it.")))
    member_register_subscriptions.detach_for_delete(locked)
    locked.delete()
