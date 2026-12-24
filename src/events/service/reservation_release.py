"""Release of the unpaid reservations of a cancelled event.

Lock order (docs/engineering-notes.md, "Lock order"): Payment -> HeldSeriesPass -> SeriesPass -> TicketTier -> Ticket
-> DiscountCode, each in pk order. No function here calls Stripe while it holds a lock.
"""

import typing as t
from decimal import Decimal
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    HeldSeriesPass,
    Payment,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
)
from events.models.ticket import CancellationSource
from events.service import day_membership_service, discount_code_service, refund_service, ticket_service
from events.service.offline_payment_state import record_offline_payment_kept
from events.service.pending_checkout import expire_stripe_sessions_best_effort
from events.service.series_pass_cancellation_service import _claim_and_release_pending_pass
from events.service.vat_service import distribute_amount_across_items
from events.utils.currency import to_stripe_amount


@transaction.atomic
def cancel_ticket_of_cancelled_event(
    ticket_id: UUID | str, *, cancelled_by: RevelUser | None, pending_only: bool = False
) -> None:
    """Cancel one ticket of a cancelled event and give back its place and discount use.

    A PENDING Payment becomes FAILED, so a payment that still arrives is refunded. A captured payment is queued
    for its refund. A PENDING series pass ends with its last ticket that is not CANCELLED; until then, its price
    goes down by the share of each PENDING ticket that is released. When the ticket had an open Stripe session with
    no other payable row, the session is expired after commit.

    All Payment rows of the reservation are locked first: two jobs of one batch run one after the other, so the
    second one sees what the first one released.

    Args:
        ticket_id: The ticket to cancel.
        cancelled_by: The user who cancelled the event, if known.
        pending_only: Cancel only a PENDING ticket, and only while the event is CANCELLED.
    """
    ref = Ticket.objects.filter(pk=ticket_id).values_list("held_pass_id", "payment__reservation_id").first()
    if ref is None:
        return
    held_pass_id, reservation_id = ref
    scope = Q(reservation_id=reservation_id) if reservation_id else Q(ticket_id=ticket_id)
    payments = list(Payment.objects.select_for_update(of=("self",)).filter(scope).order_by("pk"))
    payment = next((p for p in payments if str(p.ticket_id) == str(ticket_id)), None)

    held_pass = None
    if held_pass_id is not None:
        held_pass = HeldSeriesPass.objects.select_for_update(of=("self",)).filter(pk=held_pass_id).first()
    # A new statement, after the locks above.
    state = Ticket.objects.filter(pk=ticket_id).values_list("status", "event__status").first()
    if state is None:
        return
    status, event_status = state
    if pending_only and (status != Ticket.TicketStatus.PENDING or event_status != Event.EventStatus.CANCELLED):
        return
    ending_pass = (
        _lock_ending_pass(held_pass, ticket_id)
        if held_pass is not None and held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
        else None
    )

    locked = ticket_service.lock_tier_then_ticket(
        Ticket.objects.filter(pk=ticket_id).select_related("tier", "event__organization")
    )
    ticket = locked[0] if locked else None
    if ticket is None or ticket.status == Ticket.TicketStatus.CANCELLED:
        return
    if pending_only and ticket.status != Ticket.TicketStatus.PENDING:
        return
    if ending_pass is not None:
        _claim_and_release_pending_pass(ending_pass)
    else:
        _take_ticket_off_unpaid_pass(held_pass, ticket, payment)
    open_session_id = ""
    if payment is not None and payment.status == Payment.PaymentStatus.PENDING:
        open_session_id = payment.stripe_session_id
        payment.status = Payment.PaymentStatus.FAILED
        payment.save(update_fields=["status"])
    _cancel_locked_tickets([ticket], cancelled_by, payment)
    if open_session_id:
        _expire_session_without_payable_rows(open_session_id, ticket.event.organization.stripe_account_id)


def _lock_ending_pass(held_pass: HeldSeriesPass, ticket_id: UUID | str) -> HeldSeriesPass | None:
    """Lock the SeriesPass and return ``held_pass`` when every other ticket of it is CANCELLED, else return None.

    The SeriesPass comes before the tier and the ticket in the lock order. The caller ends the pass only after the
    ticket lock: a check-in locks only the tier and the ticket, so the ticket can still change before that.
    """
    others = Ticket.objects.filter(held_pass=held_pass).exclude(pk=ticket_id)
    if others.exclude(status=Ticket.TicketStatus.CANCELLED).exists():
        return None
    list(SeriesPass.objects.select_for_update(no_key=True, of=("self",)).filter(pk=held_pass.series_pass_id))
    return held_pass


def _take_ticket_off_unpaid_pass(held_pass: HeldSeriesPass | None, ticket: Ticket, payment: Payment | None) -> None:
    """Lower the price of an unpaid pass by the share of its unpaid ticket. Call it before the ticket is cancelled.

    The share is the amount of the ticket's Payment. Without one (an offline pass) it is the same equal split and
    order as in ``confirm_held_pass_payment``, over the tickets that are not CANCELLED.
    """
    if held_pass is None or held_pass.status != HeldSeriesPass.HeldSeriesPassStatus.PENDING:
        return
    if ticket.status != Ticket.TicketStatus.PENDING:
        return
    if payment is not None:
        _lower_pass_price(held_pass, payment.amount)
        return
    live_ids = list(
        Ticket.objects.filter(held_pass=held_pass)
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .order_by("event__start", "pk")
        .values_list("pk", flat=True)
    )
    shares = distribute_amount_across_items(held_pass.price_paid, len(live_ids))
    _lower_pass_price(held_pass, shares[live_ids.index(ticket.pk)])


def _lower_pass_price(held_pass: HeldSeriesPass, amount: Decimal) -> None:
    """Take the share of released tickets off the price of an unpaid pass. The caller holds the pass lock."""
    held_pass.price_paid -= amount
    # updated_at is part of the content hash of the pass files, which print the price.
    held_pass.save(update_fields=["price_paid", "updated_at"])


def release_cancelled_events_of_pass(held_pass: HeldSeriesPass) -> None:
    """Release the PENDING tickets of an unpaid offline pass whose event is CANCELLED, before its confirmation.

    The confirmation can run before the release job. The caller holds the HeldSeriesPass lock in a transaction and
    reads the pass again after this call: its price can be lower, and it can have ended. The tiers of the release and
    of the activation backfill are locked in one pk-ordered pass, as in :func:`lock_for_completed_session`.
    """
    tickets = list(
        Ticket.objects.filter(
            held_pass=held_pass, status=Ticket.TicketStatus.PENDING, event__status=Event.EventStatus.CANCELLED
        )
        .order_by("pk")
        .values_list("pk", "tier_id")
    )
    if not tickets:
        return
    list(SeriesPass.objects.select_for_update(no_key=True, of=("self",)).filter(pk=held_pass.series_pass_id))
    linked_tiers = SeriesPassTierLink.objects.filter(series_pass_id=held_pass.series_pass_id).values_list(
        "tier_id", flat=True
    )
    list(
        TicketTier.objects.select_for_update(of=("self",))
        .filter(pk__in={*(tier_id for _pk, tier_id in tickets), *linked_tiers})
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for ticket_id, _tier_id in tickets:
        cancel_ticket_of_cancelled_event(ticket_id, cancelled_by=None, pending_only=True)


def _cancel_locked_tickets(tickets: list[Ticket], cancelled_by: RevelUser | None, payment: Payment | None) -> None:
    """Cancel tickets of a cancelled event. The caller holds their Payment, tier and ticket locks.

    The queryset ``.update()`` sends no ``post_save``: attendees get the one event-cancelled notification, and the
    attendee count rebuild is dispatched here. ``payment`` is the ticket's locked Payment, when one ticket is given.
    """
    # Imported here to avoid a cycle (events.tasks imports this module).
    from events.tasks.attendees import dispatch_attendee_rebuild

    previous = {ticket.pk: ticket.status for ticket in tickets}
    for ticket in tickets:
        TicketTier.objects.filter(pk=ticket.tier_id, quantity_sold__gt=0).update(quantity_sold=F("quantity_sold") - 1)
        record_offline_payment_kept(ticket)
    # Unfinished checkouts give the code's use back (after the tier locks). A confirmed ticket keeps it.
    discount_code_service.release_discount_uses(
        [ticket.discount_code_id for ticket in tickets if previous[ticket.pk] == Ticket.TicketStatus.PENDING]
    )
    for ticket in tickets:
        Ticket.objects.filter(pk=ticket.pk).update(
            status=Ticket.TicketStatus.CANCELLED,
            offline_refund_amount=ticket.offline_refund_amount,
            cancelled_at=timezone.now(),
            cancelled_by=cancelled_by,
            cancellation_source=CancellationSource.EVENT_CANCELLATION,
            cancellation_reason=ticket.event.cancellation_reason or "",
            # So the reconcile sweep finds this event when the rebuild below is lost (#1575).
            updated_at=timezone.now(),
        )
        ticket.status = Ticket.TicketStatus.CANCELLED
    # A checkout that completed between the sweep's refund step and these locks was confirmed as a normal
    # sale; its ticket is now cancelled, so its money is refunded like any late payment (#1459).
    refund_service.queue_late_payment_refund_if_captured(payment)
    for ticket in tickets:
        # A queued subtask may run after the event started; what counts is whether the event was cancelled
        # (the refund sweep started, ``tickets_refund_started_at``) before it started.
        event = ticket.event
        day_membership_service.on_ticket_status_change(
            ticket,
            previous[ticket.pk],
            revoke_ignoring_start=(event.tickets_refund_started_at or timezone.now()) < event.start,
        )
        dispatch_attendee_rebuild(ticket.event_id)


def _expire_session_without_payable_rows(session_id: str, stripe_account_id: str | None) -> None:
    """Expire the Stripe session after commit, unless one of its rows can still be paid."""
    if Payment.objects.filter(
        stripe_session_id=session_id,
        status=Payment.PaymentStatus.PENDING,
        ticket__status=Ticket.TicketStatus.PENDING,
    ).exists():
        return

    # A named closure: the robust on_commit path logs a failure by ``__qualname__``.
    def expire_released_checkout_session() -> None:
        expire_stripe_sessions_best_effort([session_id], stripe_account_id)

    transaction.on_commit(expire_released_checkout_session, robust=True)


def queue_release_of_unpaid_reservations(event_id: UUID) -> None:
    """After commit, queue the release of the unpaid reservations of a cancelled event."""
    # Imported here to avoid a cycle (events.tasks imports this module).
    from events.tasks.reservations import release_unpaid_reservations

    def dispatch_reservation_release() -> None:
        release_unpaid_reservations.delay(str(event_id))

    transaction.on_commit(dispatch_reservation_release, robust=True)


def only_released_rows_are_left(payments: list[Payment], amount_total: int | None) -> bool:
    """Whether a paid session charged more than its rows, and every row left is a released one.

    The expiry sweep and a buyer's cancel delete only PENDING rows, so the FAILED row of a released ticket can be the
    only one left of a session that charged for more tickets. Nothing can be confirmed then: the whole charge is
    refunded, as for a session with no rows.
    """
    if not amount_total or any(p.status != Payment.PaymentStatus.FAILED for p in payments):
        return False
    recorded = to_stripe_amount(sum((p.amount for p in payments), Decimal("0")), payments[0].currency)
    return int(amount_total) > recorded and not (
        Ticket.objects.filter(pk__in=[p.ticket_id for p in payments])
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .exists()
    )


def lock_for_completed_session(session_id: str, payments: list[Payment]) -> set[UUID]:
    """Prepare the confirmation of a paid session for events that were cancelled meanwhile.

    Call it after the Payment locks and before the pass activation. Ticket and event statuses are read once,
    and that read decides which tickets are released. A series pass with no confirmable ticket is ended here,
    so the activation skips it. A pass that stays has its price lowered by the released payments. When a ticket is
    released, this takes the SeriesPass and TicketTier locks that the activation and the release need, all before
    any Ticket lock. A session with nothing cancelled takes no lock besides its HeldSeriesPass rows.

    Args:
        session_id: The completed Stripe Checkout Session.
        payments: The locked Payment rows of the session.

    Returns:
        The ids of the tickets to release with :func:`release_locked_tickets`.
    """
    passes = list(
        HeldSeriesPass.objects.select_for_update(of=("self",)).filter(stripe_session_id=session_id).order_by("pk")
    )
    session_ticket_ids = {p.ticket_id for p in payments}
    rows = list(
        Ticket.objects.filter(Q(pk__in=session_ticket_ids) | Q(held_pass__in=passes)).values_list(
            "pk", "status", "event__status", "tier_id", "held_pass_id"
        )
    )
    release = {
        pk: tier_id
        for pk, status, event_status, tier_id, _held in rows
        if pk in session_ticket_ids
        and status == Ticket.TicketStatus.PENDING
        and event_status == Event.EventStatus.CANCELLED
    }
    confirmable_pass_ids = {
        held_pass_id
        for pk, status, _event_status, _tier, held_pass_id in rows
        if status != Ticket.TicketStatus.CANCELLED and pk not in release
    }
    ending = [
        held
        for held in passes
        if held.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING and held.pk not in confirmable_pass_ids
    ]
    if release:
        list(
            SeriesPass.objects.select_for_update(no_key=True, of=("self",))
            .filter(pk__in=[held.series_pass_id for held in passes])
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    for held in ending:
        _claim_and_release_pending_pass(held)
    held_pass_of = {pk: held_pass_id for pk, _status, _event_status, _tier, held_pass_id in rows}
    for held in passes:
        released = [p.amount for p in payments if p.ticket_id in release and held_pass_of[p.ticket_id] == held.pk]
        if released and held.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING and held not in ending:
            _lower_pass_price(held, sum(released, Decimal("0")))
    if release:
        # Read after the SeriesPass locks: a new tier link needs that lock, so no link can be added now.
        staying = [held.series_pass_id for held in passes if held.pk in confirmable_pass_ids]
        linked_tiers = SeriesPassTierLink.objects.filter(series_pass_id__in=staying).values_list("tier_id", flat=True)
        list(
            TicketTier.objects.select_for_update(of=("self",))
            .filter(pk__in={*release.values(), *linked_tiers})
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    return set(release)


def release_locked_tickets(release_ids: t.Collection[UUID], tickets_by_id: dict[t.Any, Ticket]) -> None:
    """Cancel the tickets that :func:`lock_for_completed_session` chose, after their Ticket locks.

    Their payments are then recorded as late payments, so they are refunded.
    """
    if release_ids:
        _cancel_locked_tickets([tickets_by_id[pk] for pk in sorted(release_ids)], None, None)
