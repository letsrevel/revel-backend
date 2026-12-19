"""Subscriptions that belong to a member register entry (#1874).

An OFFLINE subscription that staff open on an unlinked open STANDARD register entry has ``user=None`` and
``record`` set. It grants nothing and notifies nobody. When the entry is linked to an account (or merged
into a linked entry), the subscription moves to that account. ``record`` stays set (the origin pointer), so
an unlink, or the erasure of the account, can hand the subscription back to the entry.

Lock order everywhere: user (where a path takes it) -> advisory (lock_register_transfer) -> subscription ->
member -> record.
Never lock "the subscriptions of a user" with ``user_id=None``: that value matches every account-less row of
every entry.
"""

import typing as t
from datetime import datetime
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import SubscriptionAuthorityRequiredError, SubscriptionTransferCollisionError
from events.models import MembershipPayment, MembershipRecord, MembershipSubscription

_REGISTER_TRANSFER_LOCK_CLASS = 7_314_004


def lock_register_transfer(organization_id: UUID, user_id: UUID) -> None:
    """Take the transaction-scoped advisory lock for one (organization, account) pair (#1950).

    It serializes a create and a transfer of a live subscription for the same (organization, account), so the
    one-live-subscription unique index is never the arbiter. The lock itself never locks the account row.
    A link, merge or approval that waits for it already holds the account row (NO KEY UPDATE). So while an
    ONLINE checkout holds the advisory lock across its Stripe calls, such a waiter holds that one account row
    for as long. The blast radius is one account.
    Order position: after the account row lock (where a path takes one), before subscription locks. A hash
    collision only serializes two unrelated pairs.

    Raises:
        RuntimeError: Called outside a transaction. A transaction-scoped lock would be released at once.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("lock_register_transfer must run inside a transaction.")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [_REGISTER_TRANSFER_LOCK_CLASS, f"{organization_id}:{user_id}"],
        )


def held_member_after_link() -> bool | None:
    """Value of ``held_member`` for a subscription that moved to an account (owner call OC1).

    False: member access comes from the open register entry, not from the subscription, so the first
    payment later only aligns the tier and sends the receipt. Return True to hold the member until
    the first payment instead (the mirror would then close the open entry).
    """
    return False


def hand_back_on_erasure() -> bool:
    """Whether account erasure hands entry-origin subscriptions back to their entry (owner call OC2).

    True: the subscription and its payments stay on the register entry (the legal log) instead of
    cascading away with the account.
    """
    return True


def require_authority(rows: t.Iterable[MembershipSubscription], can_manage_subscriptions: bool) -> None:
    """Refuse (403) a transition that cancels or moves a LIVE subscription when the requester lacks the right.

    ``rows`` are exactly the rows the transition is about to cancel or move, read under the locks. A terminal row
    needs no right. Call it before any write.

    Raises:
        SubscriptionAuthorityRequiredError: A row is live and ``can_manage_subscriptions`` is False.
    """
    if not can_manage_subscriptions and any(not s.is_terminal for s in rows):
        raise SubscriptionAuthorityRequiredError


def accountless_rows_of(subs: t.Iterable[MembershipSubscription], record_id: UUID) -> list[MembershipSubscription]:
    """The account-less rows of ``record_id`` among the locked ``subs`` (what a link or merge moves)."""
    return [s for s in subs if s.user_id is None and s.record_id == record_id]


def lock_record_subscriptions(
    record_id: UUID,
    user_id: UUID | None = None,
    absorbed_ids: t.Sequence[UUID] = (),
    also_accountless_of: t.Sequence[UUID] = (),
) -> list[MembershipSubscription]:
    """Lock, in pk order, the subscriptions that a link, merge, unlink or end of ``record_id`` can touch.

    That is every account-less subscription of the entry (live and terminal), and, when ``user_id`` is given,
    the entry-origin rows of that user (``record=record_id``, any status) and the user's live subscriptions
    in the entry's organization. ``absorbed_ids`` adds the rows of ``user_id`` that came from those entries (the
    entries merged into ``record_id``). ``also_accountless_of`` adds the account-less rows of other entries, so a
    merge locks both entries in one pk-ordered statement. Call it right after the user lock and before the member and
    record locks.
    """
    scope = Q(user__isnull=True, record_id__in=[record_id, *also_accountless_of])
    if user_id is not None:
        scope |= Q(user_id=user_id, record_id__in=[record_id, *absorbed_ids])
        # A separate plain read (not a subquery), so no register table shows up inside the locking statement.
        organization_id = (
            MembershipRecord.objects.filter(pk=record_id).values_list("organization_id", flat=True).first()
        )
        if organization_id is not None:
            scope |= Q(user_id=user_id, organization_id=organization_id) & ~Q(
                status__in=MembershipSubscription.TERMINAL_STATUSES
            )
    return list(MembershipSubscription.objects.select_for_update(of=("self",)).filter(scope).order_by("pk"))


def entry_changed_error() -> HttpError:
    """The 409 for a register entry that got a new subscription while a write was waiting for its lock."""
    return HttpError(409, str(_("This register entry changed while it was being updated; reload it and try again.")))


def new_accountless_since(held: t.Iterable[MembershipSubscription], record_id: UUID) -> bool:
    """Whether the entry owns an account-less subscription that is not in ``held`` (a creator committed meanwhile).

    Call it after the record lock. The row is not locked here (see :func:`reread_accountless`).
    """
    held_pks = {s.pk for s in held}
    return any(s.pk not in held_pks for s in MembershipSubscription.objects.owned_by_record(record_id))


def reread_accountless(subs: list[MembershipSubscription], record_id: UUID) -> list[MembershipSubscription]:
    """Return ``subs`` after a re-read of the account-less rows of ``record_id``, taken after the record lock.

    A creator holds the record lock while it inserts, so after the caller's record lock no new row can appear. A
    row that committed between the first lock and the record lock is NOT locked here: another transaction that
    follows the lock order may already hold it and wait for the record lock we hold, so locking it now could
    deadlock. Answer 409 instead; the caller retries and the first lock then covers the row.

    Raises:
        HttpError: 409 when the entry owns an account-less row that ``subs`` did not lock.
    """
    if new_accountless_since(subs, record_id):
        raise entry_changed_error()
    return subs


def lock_all_record_subscriptions(
    record_id: UUID, user_id: UUID | None = None, organization_id: UUID | None = None
) -> list[MembershipSubscription]:
    """Lock, in one pk-ordered statement, every subscription whose origin is ``record_id`` (any owner or status).

    With ``user_id`` and ``organization_id`` it also locks that user's live subscriptions in the organization, so a
    caller that goes on to lock the member (``_live_access_row``) need not lock them again.
    """
    scope = Q(record_id=record_id)
    if user_id is not None and organization_id is not None:
        scope |= Q(user_id=user_id, organization_id=organization_id) & ~Q(
            status__in=MembershipSubscription.TERMINAL_STATUSES
        )
    return list(MembershipSubscription.objects.select_for_update(of=("self",)).filter(scope).order_by("pk"))


def accountless_live(record_id: UUID) -> MembershipSubscription | None:
    """The live account-less subscription of the entry, if any (the model allows at most one)."""
    return MembershipSubscription.objects.owned_by_record(record_id).live().first()


def collides(record: MembershipRecord, user: RevelUser) -> bool:
    """Whether linking ``record`` to ``user`` would give the user two live subscriptions in the organization."""
    return (
        MembershipSubscription.objects.owned_by_record(record.pk).live().exists()
        and MembershipSubscription.objects.filter(user=user, organization_id=record.organization_id).live().exists()
    )


def raise_if_collides(record: MembershipRecord, user: RevelUser) -> None:
    """Refuse (400) a link or merge that ``collides`` for; staff reconcile the two subscriptions first."""
    if collides(record, user):
        raise HttpError(
            400,
            str(
                _(
                    "This register entry has a live subscription and the account already has one. "
                    "Cancel one of them first."
                )
            ),
        )


def _save_without_member_sync(sub: MembershipSubscription, fields: list[str]) -> None:
    """Save ``fields`` of ``sub`` (history is recorded) with the member-sync signal switched off.

    Read by ``sync_member_from_subscription``: a moved terminal paid row would cancel the member the link
    just activated.
    """
    sub._skip_member_sync = True  # type: ignore[attr-defined]
    try:
        sub.save(update_fields=fields)
    finally:
        del sub._skip_member_sync  # type: ignore[attr-defined]


def _last_account_id(sub: MembershipSubscription) -> UUID | None:
    """The last account that owned ``sub`` before now, from its history (None if it never had one)."""
    return t.cast(
        UUID | None,
        sub.history.exclude(user_id=None).order_by("-history_date").values_list("user_id", flat=True).first(),
    )


def _save_owner(
    sub: MembershipSubscription,
    *,
    user: RevelUser | None,
    held_member: bool | None,
    record: MembershipRecord | None = None,
) -> None:
    """Change the owner of ``sub`` through ``save`` (history is recorded) without touching any member.

    ``record`` also re-points the origin entry.
    """
    sub.user = user
    sub.held_member = held_member
    fields = ["user", "held_member", "updated_at"]
    if user is not None and sub.renewal_reminded_for is not None and _last_account_id(sub) != user.pk:
        # The stamp belonged to another account: the new owner gets the reminder for the current period.
        # A hand-back keeps it (rows without an account are never reminded), so an unlink and a re-link to
        # the same account do not remind that account twice for one period.
        sub.renewal_reminded_for = None
        fields.append("renewal_reminded_for")
    if record is not None:
        sub.record = record
        fields.append("record")
    _save_without_member_sync(sub, fields)


def transfer_to_account(record: MembershipRecord, user: RevelUser, subs: list[MembershipSubscription]) -> int:
    """Move the account-less subscriptions of ``record`` found in the locked ``subs`` to ``user``.

    ``record`` stays set on each row (origin). Returns how many moved. The caller already refused a collision;
    a live subscription that still got in raises :class:`SubscriptionTransferCollisionError` (#1950), which the
    callers' atomic blocks roll back in full.
    """
    moved = [s for s in subs if s.user_id is None and s.record_id == record.pk]
    for sub in moved:
        try:
            with transaction.atomic():
                _save_owner(sub, user=user, held_member=held_member_after_link())
        except (IntegrityError, ValidationError) as exc:
            raise SubscriptionTransferCollisionError(str(exc)) from exc
    return len(moved)


def hand_back_to_record(record: MembershipRecord, user_id: UUID, *, can_manage_subscriptions: bool = False) -> int:
    """Give every subscription of ``user_id`` that originates from ``record`` back to the entry (``user=None``).

    Live and terminal rows. Call it with the rows locked (see :func:`lock_record_subscriptions`) and before a
    member cancel, so the cancel does not see them. At most one live row can exist, because a link that would
    give an entry two live subscriptions is refused; if that ever fails, the call answers 409. A live row needs
    ``can_manage_subscriptions`` (403 otherwise, before any write).
    """
    owned = list(MembershipSubscription.objects.filter(record=record, user_id=user_id).order_by("pk"))
    live = [s for s in owned if not s.is_terminal]
    if len(live) > 1 or (live and MembershipSubscription.objects.owned_by_record(record.pk).live().exists()):
        raise HttpError(409, str(_("This register entry would own two live subscriptions; cancel one first.")))
    require_authority(owned, can_manage_subscriptions)
    for sub in owned:
        _save_owner(sub, user=None, held_member=sub.held_member)
    return len(owned)


def hand_back_absorbed_to_survivor(
    survivor: MembershipRecord, user_id: UUID, *, can_manage_subscriptions: bool = False
) -> int:
    """Unlink of a linked survivor: the subscriptions that merges moved to its account go to the survivor itself.

    Rows of ``user_id`` whose origin is an entry merged into ``survivor`` become account-less and are re-pointed
    to ``survivor`` (``record=survivor``), as a merge into an account-less survivor does. Call it after the
    survivor lost its account and after :func:`hand_back_to_record`, with the rows locked (see
    :func:`lock_record_subscriptions`). Answers 409 when the survivor would own two live subscriptions. A live row
    needs ``can_manage_subscriptions`` (403 otherwise, before any write).
    """
    absorbed_ids = list(MembershipRecord.objects.filter(merged_into=survivor).values_list("pk", flat=True))
    owned = list(MembershipSubscription.objects.filter(record_id__in=absorbed_ids, user_id=user_id).order_by("pk"))
    live = [s for s in owned if not s.is_terminal]
    if len(live) > 1 or (live and accountless_live(survivor.pk) is not None):
        raise HttpError(409, str(_("This register entry would own two live subscriptions; cancel one first.")))
    require_authority(owned, can_manage_subscriptions)
    for sub in owned:
        _save_owner(sub, user=None, held_member=sub.held_member, record=survivor)
    return len(owned)


def hand_back_for_erased_account(user: RevelUser) -> int:
    """Before the account is deleted: hand every entry-origin subscription of ``user`` back to its entry (OC2).

    Does nothing when :func:`hand_back_on_erasure` is False (the rows then cascade with the account).
    The register entry itself loses its user through SET_NULL on delete, so the subscription ends up on an
    account-less entry again.
    """
    if not hand_back_on_erasure():
        return 0
    with transaction.atomic():
        owned = list(
            MembershipSubscription.objects.select_for_update(of=("self",))
            .filter(user=user, record__isnull=False)
            .order_by("pk")
        )
        for sub in owned:
            _save_owner(sub, user=None, held_member=sub.held_member)
    return len(owned)


def _require_same_tier(moved: list[MembershipSubscription], survivor: MembershipRecord) -> None:
    """Refuse (400) a merge that would put a live subscription on another tier than the surviving entry.

    A subscription save aligns the member's tier to its plan's tier, so the survivor would silently change tier.
    """
    if any(not s.is_terminal and s.plan.tier_id != survivor.tier_id for s in moved):
        raise HttpError(400, str(_("The entry's subscription is on another tier than the surviving entry.")))


def repoint_to_survivor(
    absorbed: MembershipRecord, survivor: MembershipRecord, subs: list[MembershipSubscription]
) -> None:
    """Merge into an account-less survivor: the absorbed entry's account-less subscriptions move to it.

    Refuses (400) when both entries own a live one. A later un-merge cannot restore this: the subscriptions
    stay on the survivor.
    """
    moved = [s for s in subs if s.user_id is None and s.record_id == absorbed.pk]
    if any(not s.is_terminal for s in moved) and accountless_live(survivor.pk) is not None:
        raise HttpError(400, str(_("Both register entries have a live subscription. Cancel one of them first.")))
    _require_same_tier(moved, survivor)
    for sub in moved:
        sub.record = survivor
        sub.save(update_fields=["record", "updated_at"])


def follow_merge(absorbed: MembershipRecord, survivor: MembershipRecord, subs: list[MembershipSubscription]) -> None:
    """After ``absorbed`` was merged into (or attached to) ``survivor``: its account-less subscriptions follow.

    A linked survivor is treated as a link of the absorbed entry (collision is a 400, else they move to its
    account). An account-less survivor takes them over by re-pointing. The caller runs this inside the merge
    transaction, so a 400 undoes the merge.
    """
    if survivor.user is None:
        repoint_to_survivor(absorbed, survivor, subs)
    else:
        raise_if_collides(absorbed, survivor.user)
        _require_same_tier([s for s in subs if s.user_id is None and s.record_id == absorbed.pk], survivor)
        transfer_to_account(absorbed, survivor.user, subs)


def live_accountless_of(subs: t.Iterable[MembershipSubscription], record_id: UUID) -> MembershipSubscription | None:
    """The live account-less row of ``record_id`` among the locked ``subs``: the row an authority check covered."""
    return next((s for s in accountless_rows_of(subs, record_id) if not s.is_terminal), None)


def cancel_entry_subscription(live: MembershipSubscription | None, end: datetime, now: datetime) -> None:
    """Cancel ``live``, the row the authority check covered, when an entry ends at ``end`` (now: at once)."""
    from events.service.subscription.lifecycle import cancel_subscription  # lazy: lifecycle is a big module

    if live is not None:
        cancel_subscription(live, immediate=end <= now)


def refuse_tier_edit_with_live_subscription(record: MembershipRecord) -> None:
    """A live account-less subscription pins the entry's tier (its plan has that tier)."""
    if accountless_live(record.pk) is not None:
        raise HttpError(409, str(_("This register entry has a live subscription; end it before changing the tier.")))


def detach_for_delete(record: MembershipRecord) -> None:
    """Prepare deleting ``record``: drop its account-less subscriptions and detach the moved ones.

    Refuses (409) when an account-less subscription owned by the entry has any payment row (a voided one
    too): the payment history must not vanish with the entry. Rows that moved to an account keep living there
    with ``record`` cleared. Call it with the subscriptions locked.
    """
    owned = MembershipSubscription.objects.owned_by_record(record.pk)
    if MembershipPayment.objects.filter(subscription__in=owned).exists():
        raise HttpError(409, str(_("This register entry has recorded membership payments; it cannot be deleted.")))
    for sub in owned:
        sub.delete()
    for sub in MembershipSubscription.objects.filter(record=record, user__isnull=False):
        sub.record = None
        _save_without_member_sync(sub, ["record", "updated_at"])


def has_account_less_subscription(record_pk: UUID | OuterRef) -> Exists:
    """``Exists`` expression: the entry owns an account-less subscription (live or terminal)."""
    return Exists(MembershipSubscription.objects.owned_by_record(record_pk))
