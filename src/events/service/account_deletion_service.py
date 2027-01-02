"""Account deletion, events side: kept holdings, holder snapshots, and the release of unfinished checkouts."""

import dataclasses
import typing as t
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import structlog
from django.db import transaction
from django.db.models import F, Max, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from events.models import (
    Event,
    HeldSeriesPass,
    Payment,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
    WaitlistOffer,
)
from events.service.discount_code_service import release_discount_uses
from events.service.holder_visibility import is_known_holder_id
from events.service.pending_checkout import expire_stripe_sessions_best_effort
from events.service.ticket_service import lock_tier_then_ticket
from events.service.waitlist_service import enqueue_waitlist_processing

if t.TYPE_CHECKING:
    from accounts.models import RevelUser

# A deleted account keeps its issued tickets and passes while an event they cover ended less than this long ago.
HOLDINGS_RETENTION = timedelta(days=120)


@dataclasses.dataclass(frozen=True)
class KeptHoldings:
    """The tickets and held series passes that a deleted account keeps (see :func:`kept_holdings`)."""

    ticket_ids: frozenset[t.Any]
    pass_ids: frozenset[t.Any]

    def __bool__(self) -> bool:
        return bool(self.ticket_ids or self.pass_ids)


def kept_holdings(user: "RevelUser", now: datetime) -> KeptHoldings:
    """The issued holdings that deleting ``user`` must keep, so that the holder can still use them.

    - An ACTIVE or CHECKED_IN ticket whose event ends at or after ``now - HOLDINGS_RETENTION``.
    - Every ACTIVE held series pass, also one whose series has no event yet: it can still cover future
      events.
    - The held pass of every kept ticket. ``Ticket.held_pass`` is ``RESTRICT``, so the pass of a kept
      ticket cannot be deleted while the ticket stays.

    ``events.service.kept_holdings_cleanup`` removes each kept ticket and pass when its own time is over.

    Call it after ``release_capacity_of_account`` in the same transaction: the statuses are then read
    under the row locks that it holds. The comparison uses full datetimes, never dates.
    """
    cutoff = now - HOLDINGS_RETENTION
    ticket_rows = list(
        Ticket.objects.filter(user=user, status__in=Ticket.ATTENDING_STATUSES, event__end__gte=cutoff).values_list(
            "pk", "held_pass_id"
        )
    )
    pass_ids = set(
        HeldSeriesPass.objects.filter(user=user, status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE).values_list(
            "pk", flat=True
        )
    )
    pass_ids |= {held_pass_id for _pk, held_pass_id in ticket_rows if held_pass_id is not None}
    return KeptHoldings(ticket_ids=frozenset(pk for pk, _held in ticket_rows), pass_ids=frozenset(pass_ids))


def _last_link_end(links: QuerySet[SeriesPassTierLink]) -> Subquery:
    """The latest event end of the tier links in ``links`` of a held pass."""
    own = links.filter(series_pass=OuterRef("series_pass_id")).order_by().values("series_pass")
    return Subquery(own.annotate(last=Max("event__end")).values("last"))


def _last_covered_end(**event_filter: t.Any) -> Greatest:
    """The latest event end of a held pass, over its covered events and its tickets, or NULL.

    A cancelled event is not covered (``SeriesPass.covered_tier_links``). Its ticket still counts: it holds the pass.
    """
    links = SeriesPassTierLink.objects.filter(**event_filter).exclude(event__status=Event.EventStatus.CANCELLED)
    tickets = Ticket.objects.filter(held_pass=OuterRef("pk"), **event_filter).order_by().values("held_pass")
    # GREATEST of Postgres ignores NULL.
    return Greatest(_last_link_end(links), Subquery(tickets.annotate(last=Max("event__end")).values("last")))


def with_last_end(passes: QuerySet[HeldSeriesPass]) -> QuerySet[HeldSeriesPass]:
    """Annotate ``last_end``, the end of the last covered event, or None for a pass that never covered an event.

    The live events come first, so an event that moves also moves the limit. The stored date counts when no covered
    event is left, and the cancelled events count when nothing else is known.
    """
    return passes.annotate(
        last_end=Coalesce(_last_covered_end(), "last_covered_end", _last_link_end(SeriesPassTierLink.objects.all()))
    )


def store_last_covered_ends(passes: QuerySet[HeldSeriesPass], now: datetime) -> None:
    """Write ``last_covered_end`` on ``passes``, so that their events, and the links, can be deleted later.

    Only events that are over count: a future event can still be cancelled, moved or deleted.
    """
    ended = passes.annotate(ended=_last_covered_end(event__end__lt=now)).filter(ended__isnull=False)
    changed = ended.exclude(last_covered_end=F("ended"))
    for pass_id, end in list(changed.values_list("pk", "ended")):
        HeldSeriesPass.objects.filter(pk=pass_id).update(last_covered_end=end)


def snapshot_holders(user: "RevelUser", kept: KeptHoldings) -> None:
    """Copy the holder name and email onto the kept tickets and passes, before the account is anonymised.

    It also clears the buyer's note and typed pronouns on the kept tickets, and stores the last covered end of the
    kept passes.

    The kept name is the name that the organization already had. A ticket keeps a ``guest_name`` that is
    already set (it can name another person). A ticket without one gets the account name only when its
    organization knows the holder (``is_known_holder_id``): staff saw the profile name of that holder
    before the erasure. For any other holder (an unconfirmed guest checkout without a ticket name) staff
    saw only the email, so ``guest_name`` stays empty. A pass holder is always known to the organization
    of the pass. The name is the preferred or full name, never the username, because the username is
    often the email address.

    Call it before the cascade: the cascade deletes rows that make the holder known.
    """
    name = (user.preferred_name or user.get_full_name()).strip()[:255]
    tickets = Ticket.objects.filter(pk__in=kept.ticket_ids)
    # The note and the typed pronouns are the buyer's own words: they do not stay (#2116, #2117).
    tickets.update(holder_email=user.email, note="", guest_pronouns="")
    # A group companion (#1770) and the person of a day membership ticket (#2072) are not the buyer: no name.
    unnamed = tickets.filter(guest_name="", day_member__isnull=True).filter(
        Q(group_id__isnull=True) | Q(group_id=F("pk"))
    )
    organization_ids = set(unnamed.values_list("event__organization_id", flat=True))
    known_to = [organization_id for organization_id in organization_ids if is_known_holder_id(organization_id, user.pk)]
    unnamed.filter(event__organization_id__in=known_to).update(guest_name=name)
    passes = HeldSeriesPass.objects.filter(pk__in=kept.pass_ids)
    passes.update(holder_name=name, holder_email=user.email)
    # The cascade also deletes older tickets of a pass that stays.
    store_last_covered_ends(passes, timezone.now())


def lock_holdings_of_account(user: "RevelUser") -> tuple[list[Ticket], list[HeldSeriesPass]]:
    """Lock the tickets and held passes of ``user``, with their payments, series passes and tiers. Change nothing.

    The canonical lock order: Payment -> HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket, each in pk order.
    The Payment lock also takes the payments of the account for tickets of other persons.

    Returns:
        The locked tickets and the locked held passes, with the statuses read under the locks.
    """
    ticket_ids = list(Ticket.objects.filter(user=user).values_list("pk", flat=True))
    held_ids = list(HeldSeriesPass.objects.filter(user=user).values_list("pk", flat=True))
    list(
        Payment.objects.select_for_update(of=("self",))
        .filter(Q(ticket_id__in=ticket_ids) | Q(user=user))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    locked_passes = list(
        HeldSeriesPass.objects.select_for_update(of=("self",)).filter(pk__in=held_ids, user=user).order_by("pk")
    )
    pass_ids = sorted({held.series_pass_id for held in locked_passes})
    list(
        SeriesPass.objects.select_for_update(of=("self",))
        .filter(pk__in=pass_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return list(lock_tier_then_ticket(Ticket.objects.filter(pk__in=ticket_ids, user=user))), locked_passes


def release_capacity_of_account(user: "RevelUser") -> None:
    """Give back the tier and series-pass slots of the unfinished checkouts that deleting ``user`` cascades away.

    Call it inside the deletion transaction, before ``user.delete()``. Only PENDING tickets and PENDING
    held passes give back their slot, like the checkout reclaim. An issued ticket or pass (ACTIVE or
    checked in) keeps its slot: deleting an account does not cancel what was bought, and giving the slot
    back could sell the same place twice.

    One locked snapshot drives every release: :func:`lock_holdings_of_account`, then the DiscountCode rows,
    with statuses read only under those locks. Decrements are floored at zero, and the freed events get waitlist
    processing. The payments of the account for tickets of other persons are locked too: they cascade with the
    account, and ``platform_fee_record_service`` copies them.
    After commit, the open Stripe Checkout sessions of the pending payments and passes are expired.
    """
    # A checkout or pass purchase cannot insert a row for this account now: it waits for the account row lock
    # that the deletion task holds (``lock_account_for_checkout``).
    # ponytail: a waitlist offer that is written for this account after the snapshot below is cascaded by
    # ``user.delete()`` without starting the waitlist. The window is tiny; closing it would need the account
    # row lock in the waitlist processing.
    # The account's PENDING waitlist offers hold places too, and they cascade with it.
    offer_event_ids = set(
        WaitlistOffer.objects.filter(user=user, status=WaitlistOffer.WaitlistOfferStatus.PENDING).values_list(
            "event_id", flat=True
        )
    )
    locked_tickets, locked_passes = lock_holdings_of_account(user)
    pending = [ticket for ticket in locked_tickets if ticket.status == Ticket.TicketStatus.PENDING]

    for tier_id, count in sorted(Counter(ticket.tier_id for ticket in pending).items()):
        TicketTier.objects.filter(pk=tier_id).update(quantity_sold=Greatest(F("quantity_sold") - count, Value(0)))
    release_discount_uses(ticket.discount_code_id for ticket in pending)

    pending_passes = (held for held in locked_passes if held.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING)
    for pass_id, count in sorted(Counter(held.series_pass_id for held in pending_passes).items()):
        SeriesPass.objects.filter(pk=pass_id).update(quantity_sold=Greatest(F("quantity_sold") - count, Value(0)))

    for event_id in sorted({ticket.event_id for ticket in pending} | offer_event_ids):
        enqueue_waitlist_processing(event_id)

    _expire_open_sessions_after_commit(
        user, [ticket.pk for ticket in locked_tickets], [held.pk for held in locked_passes]
    )


def release_capacity_of_force_deleted_holdings(user: "RevelUser") -> None:
    """Give back the places of the issued holdings that a force full delete removes with ``user`` (#1631).

    A normal deletion keeps the ACTIVE and CHECKED_IN tickets and the ACTIVE held passes of the account, so
    their places stay taken. The superuser "Force full delete" deletes the row anyway, and the cascade removes
    those holdings. Their places on ``TicketTier.quantity_sold`` and ``SeriesPass.quantity_sold`` must go back,
    or the capacity stays lost for ever. A materialized pass ticket holds its own tier place and the pass holds
    a pass place: each is given back by the status of its own row, so nothing is counted twice.

    Call it inside the deletion transaction, after :func:`release_capacity_of_account` (it gives back the
    PENDING rows, a CANCELLED ticket gave its place back when it was cancelled) and before ``user.delete()``,
    and only for a force full delete. Discount uses stay: a confirmed ticket keeps its use.

    It locks HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket, each in pk order: a subsequence of the
    canonical order of :func:`release_capacity_of_account`, without the Payment and DiscountCode rows, which it
    does not change. In the deletion transaction these rows are already locked, so it adds no new lock order,
    and it reads the statuses under the locks. Decrements are floored at zero, and the freed events get waitlist
    processing.
    """
    # ponytail: in the deletion transaction, release_capacity_of_account already holds the held pass locks, so a
    # pass extension or backfill cannot add a ticket after the snapshot below. The open window is the one before
    # that function's own pass lock: such a ticket's tier is then locked here after the Ticket locks. Postgres
    # resolves the deadlock (the deletion rolls back and is queued again); closing it needs the account row lock
    # in the materialization path.
    ticket_ids = list(Ticket.objects.filter(user=user).values_list("pk", flat=True))
    held_ids = list(HeldSeriesPass.objects.filter(user=user).values_list("pk", flat=True))
    locked_passes = list(
        HeldSeriesPass.objects.select_for_update(of=("self",)).filter(pk__in=held_ids, user=user).order_by("pk")
    )
    list(
        SeriesPass.objects.select_for_update(of=("self",))
        .filter(pk__in=sorted({held.series_pass_id for held in locked_passes}))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    issued = [
        ticket
        for ticket in lock_tier_then_ticket(Ticket.objects.filter(pk__in=ticket_ids, user=user))
        if ticket.status in Ticket.ATTENDING_STATUSES
    ]

    for tier_id, count in sorted(Counter(ticket.tier_id for ticket in issued).items()):
        TicketTier.objects.filter(pk=tier_id).update(quantity_sold=Greatest(F("quantity_sold") - count, Value(0)))

    active_passes = (held for held in locked_passes if held.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE)
    for pass_id, count in sorted(Counter(held.series_pass_id for held in active_passes).items()):
        SeriesPass.objects.filter(pk=pass_id).update(quantity_sold=Greatest(F("quantity_sold") - count, Value(0)))

    for event_id in sorted({ticket.event_id for ticket in issued}):
        enqueue_waitlist_processing(event_id)


def _expire_open_sessions_after_commit(user: "RevelUser", ticket_ids: list[t.Any], held_ids: list[t.Any]) -> None:
    """After commit, expire the Stripe Checkout sessions of the PENDING payments and passes that cascade away.

    Without its Payment rows, a later ``checkout.session.completed`` has nothing to reconcile, so the
    session must not stay payable. Best effort, like the other paths that end a pending checkout: a
    failed expire is logged with the session id and the user id, and the other sessions still go.
    """
    sessions_by_account: dict[str | None, set[str]] = defaultdict(set)
    payment_sessions = (
        Payment.objects.filter(Q(ticket_id__in=ticket_ids) | Q(user=user), status=Payment.PaymentStatus.PENDING)
        .exclude(stripe_session_id="")
        .values_list("stripe_session_id", "ticket__event__organization__stripe_account_id")
    )
    pass_sessions = (
        HeldSeriesPass.objects.filter(pk__in=held_ids, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING)
        .exclude(stripe_session_id="")
        .values_list("stripe_session_id", "series_pass__event_series__organization__stripe_account_id")
    )
    for session_id, account_id in [*payment_sessions, *pass_sessions]:
        sessions_by_account[account_id].add(session_id)
    if not sessions_by_account:
        return
    user_id = str(user.pk)

    # A named closure, not functools.partial: the robust on_commit path logs a failure by __qualname__.
    def expire_account_sessions() -> None:
        with structlog.contextvars.bound_contextvars(user_id=user_id):
            for account_id, session_ids in sessions_by_account.items():
                expire_stripe_sessions_best_effort(sorted(session_ids), account_id)

    transaction.on_commit(expire_account_sessions, robust=True)
