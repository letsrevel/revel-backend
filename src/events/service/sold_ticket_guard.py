"""Refuse an event or series delete while it holds a ticket other than an unfinished checkout (#1784)."""

from django.db.models import QuerySet
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from events.exceptions import EventHasTicketsError
from events.models import Ticket

EVENT_HAS_TICKETS_MESSAGE = _("This event has tickets and cannot be deleted. Cancel the event instead.")
SERIES_HAS_TICKETS_MESSAGE = _(
    "This series has events with tickets and cannot be deleted. Cancel those events instead."
)


def sold_tickets(tickets: QuerySet[Ticket]) -> QuerySet[Ticket]:
    """The tickets of ``tickets`` that are not PENDING: ACTIVE, CHECKED_IN and CANCELLED ones have payment records."""
    return tickets.exclude(status=Ticket.TicketStatus.PENDING)


def refuse_delete_with_sold_tickets(tickets: QuerySet[Ticket], message: Promise) -> None:
    """Raise ``EventHasTicketsError(message)`` if ``tickets`` holds a ticket that is not PENDING.

    Call it after the delete took its locks (``lock_for_cascade_delete(..., lock_tickets=True)``), so no PENDING
    ticket can be confirmed between this check and the delete.

    Raises:
        EventHasTicketsError: A ticket of ``tickets`` is ACTIVE, CHECKED_IN or CANCELLED.
    """
    if sold_tickets(tickets).exists():
        raise EventHasTicketsError(str(message))
