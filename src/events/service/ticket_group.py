"""Group tickets after checkout (#1770): cancel, refund, confirm and lock a group as one.

A group is N ``Ticket`` rows of one buyer and one tier. Every member has ``group_id`` = the lead ticket's id.
The lead carries all the money (its ``Payment``, ``price_paid``, discount code). A companion carries 0.00.
A route that gets any member of a group works on the lead, then copies the result to the companions in the
same transaction. A single ticket (``group_id`` NULL) is its own lead and has no companions, so every helper
here reduces to today's single-ticket behaviour for it.

Lock order is the global one (``docs/engineering-notes.md``): the ``Payment`` rows of all members (pk order),
then the ``TicketTier``, then the ``Ticket`` rows of all members (pk order).
"""

import typing as t
from datetime import datetime
from uuid import UUID

from django.db.models import F, Q, QuerySet, Value
from django.db.models.functions import Greatest
from django.shortcuts import get_object_or_404

from events.models import Payment, Ticket, TicketTier
from events.service import day_membership_service
from events.service.offline_payment_state import record_offline_payment_kept
from webhooks.service import org_events


def lead_id(ticket: Ticket) -> UUID:
    """The id of the lead ticket of ``ticket``'s group (``ticket`` itself for a single ticket)."""
    return ticket.group_id or ticket.pk


def lead_of(ticket: Ticket) -> Ticket:
    """Return the lead ticket of ``ticket``'s group.

    A single ticket or a lead is returned as given, with the relations the caller loaded. A companion
    is replaced by the lead, loaded with ``full()`` and the payment refunds, which covers every caller.

    Args:
        ticket: Any member of a group, or a single ticket.

    Returns:
        The lead ticket.

    Raises:
        Http404: The lead is gone (a group left half deleted).
    """
    if ticket.group_id is None or ticket.group_id == ticket.pk:
        return ticket
    return get_object_or_404(Ticket.objects.full().prefetch_related("payment__refunds"), pk=ticket.group_id)


def members_q(ticket: Ticket) -> Q:
    """A ``Q`` that selects every ticket of ``ticket``'s group (just ``ticket`` when it is single)."""
    return Q(group_id=ticket.group_id) if ticket.group_id else Q(pk=ticket.pk)


def has_checked_in_member(ticket: Ticket) -> bool:
    """Whether any member of the group is CHECKED_IN. A single ticket answers ``False``: it has no other members."""
    if ticket.group_id is None:
        return False
    return Ticket.objects.filter(group_id=ticket.group_id, status=Ticket.TicketStatus.CHECKED_IN).exists()


def lock_tier_then_ticket(tickets: QuerySet[Ticket]) -> list[Ticket]:
    """Lock the tiers of ``tickets`` (pk order), then the tickets themselves (pk order).

    Follows the global lock order (``TicketTier`` before ``Ticket``, see
    ``docs/engineering-notes.md``). Only the tier and ticket rows are locked
    (``of=("self",)``): joined rows from ``select_related`` stay unlocked. The tickets
    are read again under the lock, so the filters of ``tickets`` are checked against
    the committed state; a row that changed in the meantime is missing from the result.

    Call it inside ``transaction.atomic()``, after the ``Payment`` rows (and the
    ``HeldSeriesPass``/``SeriesPass`` rows) are locked and after any Stripe call.

    Args:
        tickets: Queryset that selects the tickets to lock (may use ``select_related``).

    Returns:
        The locked tickets, in pk order.
    """
    tier_ids = sorted(set(tickets.order_by().values_list("tier_id", flat=True)))
    list(
        TicketTier.objects.select_for_update(of=("self",))
        .filter(pk__in=tier_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return list(tickets.select_for_update(of=("self",)).order_by("pk"))


def lock_payments(ticket: Ticket) -> list[Payment]:
    """Lock the ``Payment`` rows of every member of the group, in pk order (the first lock of the order)."""
    q = Q(ticket__group_id=ticket.group_id) if ticket.group_id else Q(ticket_id=ticket.pk)
    return list(Payment.objects.select_for_update(of=("self",)).filter(q).order_by("pk"))


def lock_members(ticket: Ticket, *related: str) -> list[Ticket]:
    """Lock the tier, then every member of the group, in the global order. Call it after ``lock_payments``.

    Args:
        ticket: Any member of the group.
        *related: ``select_related`` paths for the locked tickets.

    Returns:
        The members that still exist, in pk order.
    """
    return lock_tier_then_ticket(Ticket.objects.filter(members_q(ticket)).select_related(*related))


def split(members: list[Ticket], ticket: Ticket) -> tuple[Ticket | None, list[Ticket]]:
    """Split locked ``members`` into the lead (``None`` when it is gone) and the companions."""
    lid = lead_id(ticket)
    return next((m for m in members if m.pk == lid), None), [m for m in members if m.pk != lid]


def lock_group(ticket: Ticket, *related: str) -> tuple[list[Payment], Ticket | None, list[Ticket]]:
    """Lock the payments, the tier and the tickets of the group; return the payments, the lead and the companions."""
    payments = lock_payments(ticket)
    lead, companions = split(lock_members(ticket, *related), ticket)
    return payments, lead, companions


def release_places(tier_id: UUID, count: int) -> None:
    """Give ``count`` places back to the tier, floored at zero. Call it under the tier lock."""
    TicketTier.objects.filter(pk=tier_id, quantity_sold__gt=0).update(
        quantity_sold=Greatest(F("quantity_sold") - count, Value(0))
    )


def cancel_companions(
    companions: list[Ticket],
    *,
    cancelled_by: t.Any,
    source: str,
    reason: str,
    now: datetime,
) -> int:
    """Cancel the companions the way the route cancelled the lead; return how many changed.

    Call it BEFORE the lead's save: the lead's save releases the buyer's potluck claims, and it judges that
    from the buyer's other attending tickets. The companions are written with a queryset ``update()``, so the
    buyer and the staff get one cancellation notification (the lead's), not one per person. The attendee
    rebuild queued by the lead's save covers their status change. A companion carries no money, so it gets
    no refund: only the ``0.00`` stamp of ``record_offline_payment_kept``.

    Args:
        companions: The locked companions.
        cancelled_by: The user who cancelled (stored on each ticket).
        source: A ``CancellationSource`` value; it is also the ``ticket.cancelled`` webhook source.
        reason: The cancellation reason.
        now: The cancellation time.

    Returns:
        The number of companions that were not CANCELLED before.
    """
    changed = 0
    for companion in companions:
        if companion.status == Ticket.TicketStatus.CANCELLED:
            continue
        record_offline_payment_kept(companion)
        previous_status = companion.status
        was_pending = previous_status == Ticket.TicketStatus.PENDING
        Ticket.objects.filter(pk=companion.pk).update(
            status=Ticket.TicketStatus.CANCELLED,
            cancelled_at=now,
            cancelled_by=cancelled_by,
            cancellation_source=source,
            cancellation_reason=reason,
            offline_refund_amount=companion.offline_refund_amount,
            updated_at=now,
        )
        companion.status = Ticket.TicketStatus.CANCELLED
        # A group tier grants no day membership today; the hook keeps a bulk write honest (#1320).
        day_membership_service.on_ticket_status_change(companion, previous_status)
        if not was_pending or org_events.was_sold(companion):  # Never sold: no ticket.cancelled.
            org_events.emit_ticket_cancelled(companion, source)
        changed += 1
    return changed


def move_companions(
    companions: list[Ticket], from_status: Ticket.TicketStatus, to_status: Ticket.TicketStatus
) -> list[Ticket]:
    """Move the companions that are ``from_status`` to ``to_status`` (confirm and unconfirm); return those moved.

    A ``save()`` on purpose: an activation issues the ticket, so the fiscal number and the notifications run.
    """
    moved = [c for c in companions if c.status == from_status]
    for companion in moved:
        companion.status = to_status
        companion.save(update_fields=["status"])
    return moved
