"""When an offline or at-the-door ticket counts as paid, and the zero-refund stamp on its cancellation (#1010, #1770).

Kept apart from ``ticket_service`` so ``ticket_group`` and the revenue code can use it without a cycle.
"""

from decimal import Decimal

from django.db.models import Q

from events.models import Ticket, TicketTier

# Single source of truth for when an offline/at-the-door ticket counts as paid. The per-row
# predicate and the revenue Q both derive from this so they cannot drift.
OFFLINE_PAID_STATUSES: dict[str, tuple[Ticket.TicketStatus, ...]] = {
    TicketTier.PaymentMethod.OFFLINE: (Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CHECKED_IN),
    TicketTier.PaymentMethod.AT_THE_DOOR: (Ticket.TicketStatus.CHECKED_IN,),
}


def offline_paid_q() -> Q:
    """Q matching offline/at-the-door tickets in a paid state (see ``OFFLINE_PAID_STATUSES``)."""
    q = Q()
    for method, statuses in OFFLINE_PAID_STATUSES.items():
        q |= Q(tier__payment_method=method, status__in=statuses)
    return q


def is_offline_paid(ticket: Ticket) -> bool:
    """Whether an offline/at-the-door ticket is in a paid state (see ``OFFLINE_PAID_STATUSES``)."""
    return ticket.status in OFFLINE_PAID_STATUSES.get(ticket.tier.payment_method, ())


def record_offline_payment_kept(ticket: Ticket) -> None:
    """Stamp a zero ``offline_refund_amount`` on a paid offline ticket about to be cancelled (#1010).

    Once the ticket is CANCELLED its status no longer says it was paid, so the revenue
    report would drop the sale. A non-null ``offline_refund_amount`` is that record: the
    organizer kept the money, minus whatever refund is recorded. Call *before* flipping the
    status (``is_offline_paid`` reads the pre-cancel status) and persist
    ``offline_refund_amount`` alongside the cancellation fields. Online and never-paid
    tickets are left untouched.
    """
    if ticket.offline_refund_amount is None and is_offline_paid(ticket):
        ticket.offline_refund_amount = Decimal("0.00")
