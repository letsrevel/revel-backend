"""Reconciling account-less register entries with accounts and linked entries (#1319).

Prevention at the source lives in :func:`events.service.member_register_linking.adopt_unlinked_record`.
This module covers what is left for staff: flagging possible matches for an application, listing possible
duplicates, merging an account-less entry into another entry, and unlinking (reversing a link or a merge).
It never imports :mod:`events.service.member_register_service`; that module may import this one's siblings.
"""

from dataclasses import dataclass, field
from uuid import UUID

import structlog
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    RegisterMatchReason,
)
from events.service import member_register_subscriptions
from events.service.holder_visibility import is_known_holder_id
from events.service.user_note_transfer import transfer_record_note
from events.utils.membership_access import visible_memberships
from events.utils.name_matching import normalize_name_for_matching

logger = structlog.get_logger(__name__)

Status = OrganizationMember.MembershipStatus


@dataclass
class RegisterMatch:
    """An unlinked register entry that may be the applicant, with why."""

    record: MembershipRecord
    reasons: list[RegisterMatchReason] = field(default_factory=list)


@dataclass
class PossibleDuplicate:
    """An unlinked entry that may be the same person as a linked open STANDARD entry."""

    unlinked: MembershipRecord
    linked: MembershipRecord
    reasons: list[RegisterMatchReason] = field(default_factory=list)


def _is_open_standard(record: MembershipRecord) -> bool:
    return record.valid_until is None and record.kind == MembershipRecord.Kind.STANDARD


def _user_full_name(user: RevelUser) -> str:
    return user.get_full_name() or user.get_display_name()


def register_matches_for_request(request: OrganizationMembershipRequest) -> list[RegisterMatch]:
    """Unlinked open STANDARD entries of the org that may be the applicant (email, name or collision claim)."""
    applicant = request.user
    email = applicant.email.casefold()
    name = normalize_name_for_matching(_user_full_name(applicant))
    # ponytail: name matching runs in Python over the org's unlinked open entries (a few thousand at most);
    # upgrade path is a normalized-name column.
    records = (
        MembershipRecord.objects.unlinked()
        .open()
        .with_note_flag()
        .with_access_state()
        .select_related("tier")
        .defer("accepted_checkboxes")
        .filter(organization_id=request.organization_id, kind=MembershipRecord.Kind.STANDARD)
        .order_by("valid_from", "created_at")
    )
    matches: list[RegisterMatch] = []
    for record in records:
        reasons: list[RegisterMatchReason] = []
        if email and record.email.casefold() == email:
            reasons.append(RegisterMatchReason.EMAIL)
        if name and normalize_name_for_matching(record.full_name) == name:
            reasons.append(RegisterMatchReason.NAME)
        if record.duplicate_claimant_id == applicant.pk:
            reasons.append(RegisterMatchReason.CLAIM)
        if reasons:
            matches.append(RegisterMatch(record, reasons))
    return matches


def possible_duplicates(organization: Organization) -> list[PossibleDuplicate]:
    """Pair unlinked entries (open or closed, not merged) with linked open STANDARD entries, by reason."""
    # ponytail: in-memory join over two queries, fine for registers of a few thousand rows;
    # upgrade path is a SQL join on lower(email) / a normalized-name column.
    unlinked = list(
        MembershipRecord.objects.unlinked()
        .with_note_flag()
        .with_access_state()
        .select_related("tier")
        .defer("accepted_checkboxes")
        .filter(organization=organization)
        .order_by("valid_from", "created_at")
    )
    linked = list(
        MembershipRecord.objects.open()
        .unmerged()
        .with_note_flag()
        .with_access_state()
        .select_related("tier", "user")
        .defer("accepted_checkboxes")
        .filter(organization=organization, kind=MembershipRecord.Kind.STANDARD, user__isnull=False)
        .order_by("valid_from", "created_at")
    )
    by_email: dict[str, list[MembershipRecord]] = {}
    by_name: dict[str, list[MembershipRecord]] = {}
    by_user: dict[UUID, list[MembershipRecord]] = {}
    for rec in linked:
        user = rec.user
        assert user is not None and rec.user_id is not None  # filtered on user__isnull=False
        for email in {rec.email.casefold(), user.email.casefold()} - {""}:
            by_email.setdefault(email, []).append(rec)
        for name in {normalize_name_for_matching(rec.full_name), normalize_name_for_matching(_user_full_name(user))}:
            if name:
                by_name.setdefault(name, []).append(rec)
        by_user.setdefault(rec.user_id, []).append(rec)

    result: list[PossibleDuplicate] = []
    for rec in unlinked:
        hits: dict[UUID, PossibleDuplicate] = {}
        candidates = [
            (RegisterMatchReason.EMAIL, by_email.get(rec.email.casefold(), []) if rec.email else []),
            (RegisterMatchReason.NAME, by_name.get(normalize_name_for_matching(rec.full_name), [])),
            (
                RegisterMatchReason.CLAIM,
                by_user.get(rec.duplicate_claimant_id, []) if rec.duplicate_claimant_id else [],
            ),
        ]
        for reason, others in candidates:
            for other in others:
                pair = hits.setdefault(other.pk, PossibleDuplicate(rec, other))
                if reason not in pair.reasons:
                    pair.reasons.append(reason)
        result.extend(hits.values())
    return result


def _lock_members(organization_id: UUID, user_ids: list[UUID | None]) -> None:
    """Lock the access rows first (the mirror locks member -> record)."""
    list(
        OrganizationMember.objects.select_for_update(of=("self",))
        .filter(organization_id=organization_id, user_id__in=[u for u in user_ids if u is not None])
        .order_by("pk")
    )


def _lock_records(*pks: UUID | None) -> dict[UUID, MembershipRecord]:
    locked = (
        MembershipRecord.objects.select_for_update(of=("self",))
        .select_related("tier", "user")
        .filter(pk__in=[pk for pk in pks if pk is not None])
        .order_by("pk")
    )
    return {r.pk: r for r in locked}


def _transfer_note_to_known_account(absorbed: MembershipRecord, survivor: MembershipRecord) -> None:
    """Move the absorbed entry's note onto the survivor's account, only when that account is a known holder.

    A merge links on staff's word alone: for an account with no standing of its own the note stays on the
    absorbed entry rather than surfacing under that account's profile (ADR-0020).
    """
    assert survivor.user_id is not None
    if is_known_holder_id(survivor.organization_id, survivor.user_id):
        transfer_record_note(absorbed, to_user_id=survivor.user_id)


def _lock_survivor_account(survivor: MembershipRecord) -> None:
    """Lock the linked survivor's account first (user -> subscription -> member -> record).

    A subscribe for that account holds this row while it inserts, so the collision check must come after it, to
    see that row once it commits. NO KEY UPDATE, as in ``link_record``: FK inserts that share-lock the user do not
    deadlock against it.
    """
    if survivor.user_id is not None:
        RevelUser.objects.select_for_update(no_key=True).filter(pk=survivor.user_id).first()
        member_register_subscriptions.lock_register_transfer(survivor.organization_id, survivor.user_id)


def _check_merge_state(survivor: MembershipRecord, absorbed: MembershipRecord, locked_user_id: UUID | None) -> None:
    """Check the locked entries of a merge. ``locked_user_id`` is the survivor account the locks covered."""
    if survivor.user_id != locked_user_id:
        # A link of the survivor committed after the unlocked read: its account is not locked. Retry.
        raise member_register_subscriptions.entry_changed_error()
    if survivor.merged_into_id is not None or absorbed.merged_into_id is not None:
        raise HttpError(400, str(_("A merged register entry cannot be merged again.")))
    if absorbed.absorbed_records.exists():
        raise HttpError(400, str(_("An entry that has absorbed other entries cannot be merged; unlink them first.")))
    if absorbed.user_id is not None:
        raise HttpError(400, str(_("Only an entry without an account can be merged into another entry.")))


def merge_records(
    survivor: MembershipRecord, absorbed: MembershipRecord, *, can_manage_subscriptions: bool = False
) -> MembershipRecord:
    """Merge the account-less ``absorbed`` entry into ``survivor`` (same org, distinct, neither merged).

    Open STANDARD absorbed: the survivor (open STANDARD too) keeps its tier, snapshot and its own
    ``valid_from`` (a merge never moves it); the absorbed entry keeps its own dates, is kept for audit
    (``merged_into``) and counts nowhere. Closed or TEMPORARY
    absorbed: it is just attached to the survivor's account. Anything else is a 400.

    Subscriptions (#1874): the absorbed entry's account-less subscriptions follow the link. Into a linked survivor
    they move to its account (origin stays the absorbed entry; both live is a 400). Into an account-less survivor
    they are re-pointed to it (both live is a 400); un-merging cannot restore that. A subscription that
    appears on the absorbed entry between the first lock and the record lock answers 409 (retry). Moving a live
    one needs ``can_manage_subscriptions`` (403 otherwise, before any write).
    """
    if survivor.pk == absorbed.pk:
        raise HttpError(400, str(_("A register entry cannot be merged into itself.")))
    if survivor.organization_id != absorbed.organization_id:
        raise HttpError(400, str(_("Register entries must belong to the same organization.")))
    with transaction.atomic():
        locked_user_id = survivor.user_id  # the account the locks below cover
        _lock_survivor_account(survivor)
        # Subscriptions before members and records.
        # One pk-ordered statement over both entries, so merge(A, B) and merge(B, A) cannot lock in opposite order.
        subs = member_register_subscriptions.lock_record_subscriptions(
            absorbed.pk, survivor.user_id, also_accountless_of=(survivor.pk,)
        )
        _lock_members(survivor.organization_id, [survivor.user_id])
        locked = _lock_records(survivor.pk, absorbed.pk)
        survivor, absorbed = locked[survivor.pk], locked[absorbed.pk]
        _check_merge_state(survivor, absorbed, locked_user_id)
        # A creator that committed before the record lock is missing from ``subs``: re-read it now.
        subs = member_register_subscriptions.reread_accountless(subs, absorbed.pk)
        member_register_subscriptions.require_authority(
            member_register_subscriptions.accountless_rows_of(subs, absorbed.pk), can_manage_subscriptions
        )

        if _is_open_standard(absorbed):
            if not _is_open_standard(survivor):
                raise HttpError(400, str(_("An open entry can only be merged into another open standard entry.")))
            absorbed.merged_into = survivor
            absorbed.invite_token = None
            absorbed.duplicate_claimant = None
            absorbed.save(update_fields=["merged_into", "invite_token", "duplicate_claimant", "updated_at"])
            # The survivor is untouched: it keeps its own start, and its own duplicate claim (if any) concerns
            # another claimant, so it stays for staff.
            if survivor.user is not None:
                _transfer_note_to_known_account(absorbed, survivor)
            else:
                transfer_record_note(absorbed, to_record=survivor)
        else:
            if survivor.user_id is None:
                raise HttpError(400, str(_("A closed entry can only be attached to an entry linked to an account.")))
            absorbed.user = survivor.user
            absorbed.invite_token = None
            absorbed.duplicate_claimant = None
            absorbed.linked_via = MembershipRecord.LinkMethod.MERGE
            absorbed.linked_at = timezone.now()
            absorbed.save(
                update_fields=["user", "invite_token", "duplicate_claimant", "linked_via", "linked_at", "updated_at"]
            )
            _transfer_note_to_known_account(absorbed, survivor)
        member_register_subscriptions.follow_merge(absorbed, survivor, subs)  # a 400 here rolls the merge back
        logger.info("member_register_merged", survivor_id=str(survivor.pk), absorbed_id=str(absorbed.pk))
        return survivor


def _lock_unlink_subscriptions(record: MembershipRecord, account_id: UUID | None) -> set[UUID]:
    """Lock the subscriptions an unlink can touch; a linked survivor also locks the rows its merges moved (#1874).

    Returns the ids of the absorbed entries whose rows were locked.
    """
    absorbed_ids = (
        list(MembershipRecord.objects.filter(merged_into=record.pk).values_list("pk", flat=True))
        if record.user_id is not None
        else []
    )
    if absorbed_ids:
        member_register_subscriptions.lock_record_subscriptions(record.pk, account_id, absorbed_ids)
    else:
        member_register_subscriptions.lock_record_subscriptions(record.pk, account_id)
    return set(absorbed_ids)


def _refuse_if_unlink_is_stale(
    record: MembershipRecord,
    current: MembershipRecord,
    locked: dict[UUID, MembershipRecord],
    account_id: UUID | None,
    locked_absorbed_ids: set[UUID],
) -> None:
    """Answer 409 when the entry changed between the unlocked reads and the record lock (#1874).

    The subscription, account and member locks covered what ``record`` showed. Something else that appeared since
    cannot be locked now without breaking the order user -> subscription -> member -> record: retry instead.
    """
    stale = current.merged_into_id != record.merged_into_id
    if not stale and current.merged_into_id is not None:
        stale = locked[current.merged_into_id].user_id != account_id  # the survivor's account was linked since
    if not stale and current.user_id is not None:
        absorbed_now = set(MembershipRecord.objects.filter(merged_into=current).values_list("pk", flat=True))
        stale = absorbed_now != locked_absorbed_ids  # an entry was merged into the linked survivor since
    if stale:
        raise member_register_subscriptions.entry_changed_error()


def unlink_record(record: MembershipRecord, *, can_manage_subscriptions: bool = False) -> MembershipRecord:
    """Reverse a merge or a link.

    Merged: the entry is a plain unlinked entry again; the survivor's ``valid_from`` is left alone (merges no longer
    move it), except for legacy merges that recorded ``merge_prior_valid_from``, which restore it. Linked and
    open STANDARD: the entry loses its account and the account's ACTIVE/PAUSED access row is CANCELLED (a reversed
    link takes away the membership it granted). Linked and closed/TEMPORARY: only the account is removed.

    Handing a live subscription back to the entry needs ``can_manage_subscriptions`` (403 otherwise, before any
    write). A subscription that only the member cancel ends (the membership-loss cascade) needs no extra right.
    """
    with transaction.atomic():
        # Subscription -> member -> record: the cancel below goes through ``update_member``, which takes it too.
        # Covers the account's live subscriptions, its entry-origin rows (live or terminal) and the entry's own.
        # A merged entry's subscriptions may sit on its survivor's account: that account is the one to lock.
        account_id = record.user_id
        if record.merged_into_id is not None:
            account_id = (
                MembershipRecord.objects.filter(pk=record.merged_into_id).values_list("user_id", flat=True).first()
            )
        locked_absorbed_ids = _lock_unlink_subscriptions(record, account_id)
        _lock_members(record.organization_id, [account_id])
        locked = _lock_records(record.pk, record.merged_into_id)
        current = locked[record.pk]
        if current.user_id != record.user_id:
            raise HttpError(409, str(_("This register entry was just linked to an account; reload it and try again.")))
        _refuse_if_unlink_is_stale(record, current, locked, account_id, locked_absorbed_ids)
        if current.merged_into_id is not None:
            survivor = locked[current.merged_into_id]
            others = list(
                MembershipRecord.objects.filter(merged_into=survivor)
                .exclude(pk=current.pk)
                .exclude(merge_prior_valid_from=None)  # only legacy merges moved the start
                .values_list("valid_from", flat=True)
            )
            # ponytail: legacy branch for merges made under the old earliest-start rule. Remove it and the
            # ``merge_prior_valid_from`` field once no row has it set (dropping the column needs its own
            # two-step rolling-deploy change).
            # Recompute only while the survivor's start is still the merge-derived one (its own start or the
            # earliest absorbed start); a start staff moved since is theirs to keep.
            own_start = current.merge_prior_valid_from
            if own_start is not None and survivor.valid_from == min([own_start, current.valid_from, *others]):
                restored = min([own_start, *others])
                if survivor.valid_until is not None:
                    restored = min(restored, survivor.valid_until)
                survivor.valid_from = restored
                survivor.save(update_fields=["valid_from", "updated_at"])
            current.merged_into = None
            current.merge_prior_valid_from = None
            current.save(update_fields=["merged_into", "merge_prior_valid_from", "updated_at"])
            if survivor.user_id is not None:
                # The merge moved the entry's subscriptions to the survivor's account: they go back (#1874).
                member_register_subscriptions.hand_back_to_record(
                    current, survivor.user_id, can_manage_subscriptions=can_manage_subscriptions
                )
            return current
        if current.user_id is None:
            raise HttpError(400, str(_("This register entry is not linked or merged.")))
        user_id = current.user_id
        was_open_standard = _is_open_standard(current)
        # The link goes first, so the mirror finds no open record for the account and leaves the register alone.
        current.user = None
        current.linked_via = None
        current.linked_at = None
        current.save(update_fields=["user", "linked_via", "linked_at", "updated_at"])
        # Before the member cancel below: the subscriptions that came from this entry go back to it (#1874).
        member_register_subscriptions.hand_back_to_record(
            current, user_id, can_manage_subscriptions=can_manage_subscriptions
        )
        member_register_subscriptions.hand_back_absorbed_to_survivor(
            current, user_id, can_manage_subscriptions=can_manage_subscriptions
        )
        if was_open_standard:
            member = (
                visible_memberships()
                .select_for_update(of=("self",))
                .filter(organization_id=current.organization_id, user_id=user_id)
                .first()
            )
            if member is not None:
                from events.service import organization_service  # lazy: avoid import cycle

                # Through the service so the member's subscriptions are cancelled too (otherwise billing continues).
                organization_service.update_member(member, status=Status.CANCELLED)
        logger.info("member_register_unlinked", record_id=str(current.pk))
        return current
