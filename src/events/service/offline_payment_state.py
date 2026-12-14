"""When an offline or at-the-door ticket counts as paid, and the zero-refund stamp on its cancellation (#1010, #1770).

Kept apart from ``ticket_service`` so ``ticket_group`` and the revenue code can use it without a cycle.
"""

from decimal import Decimal

from django.db.models import Exists, OuterRef, Q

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
    # An at-the-door group is paid when any member is checked in (#1770): the lead may not be the one who came.
    checked_in_member = Ticket.objects.filter(group_id=OuterRef("group_id"), status=Ticket.TicketStatus.CHECKED_IN)
    at_the_door_member = Q(
        tier__payment_method=TicketTier.PaymentMethod.AT_THE_DOOR,
        status=Ticket.TicketStatus.ACTIVE,
        group_id__isnull=False,
    )
    # A stamped member was paid too: the event-cancel sweep stamps the lead before it cancels the checked-in companion.
    # Only cancel paths write the stamp, so a never-paid group stays excluded.
    return q | (at_the_door_member & (Q(Exists(checked_in_member)) | Q(offline_refund_amount__isnull=False)))


def is_offline_paid(ticket: Ticket) -> bool:
    """Whether an offline/at-the-door ticket is in a paid state (see ``OFFLINE_PAID_STATUSES`` and the group rule)."""
    if ticket.status in OFFLINE_PAID_STATUSES.get(ticket.tier.payment_method, ()):
        return True
    return (
        ticket.tier.payment_method == TicketTier.PaymentMethod.AT_THE_DOOR
        and ticket.status == Ticket.TicketStatus.ACTIVE
        and ticket.group_id is not None
        and (
            ticket.offline_refund_amount is not None
            or Ticket.objects.filter(group_id=ticket.group_id, status=Ticket.TicketStatus.CHECKED_IN).exists()
        )
    )


def record_offline_payment_kept(ticket: Ticket) -> None:
    """Stamp a zero ``offline_refund_amount`` on a paid offline ticket about to be cancelled (#1010).

    Once the ticket is CANCELLED its status no longer says it was paid, so the revenue
    report would drop the sale. A non-null ``offline_refund_amount`` is that record: the
    organizer kept the money, minus whatever refund is recorded. Call *before* flipping the
    status (``is_offline_paid`` reads the pre-cancel status) and persist
    ``offline_refund_amount`` alongside the cancellation fields. Online and never-paid
    tickets are left untouched.

    A checked-in companion of an at-the-door group is what makes the group paid (#1770), but the money is
    the lead's. The event-cancel sweep runs one subtask per ticket, in any order, so the companion's subtask
    may cancel it before the lead's subtask looks. The lead is then stamped here, with a conditional update
    and no lock: the lead's own subtask locks only the lead, so this cannot deadlock. It runs before the
    companion's status changes, while ``is_offline_paid`` is still true.
    """
    if ticket.offline_refund_amount is None and is_offline_paid(ticket):
        ticket.offline_refund_amount = Decimal("0.00")
        if ticket.group_id is not None and ticket.group_id != ticket.pk:
            Ticket.objects.filter(pk=ticket.group_id, offline_refund_amount__isnull=True).update(
                offline_refund_amount=Decimal("0.00")
            )
