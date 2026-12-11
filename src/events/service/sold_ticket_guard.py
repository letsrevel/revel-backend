"""Refuse an event or series delete while it holds a ticket other than an unfinished checkout (#1784).

Also refuse it while an upcoming event has a YES or MAYBE RSVP (#1817).
"""

from django.db.models import QuerySet
from django.utils import timezone
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from events.exceptions import EventHasRSVPsError, EventHasTicketsError
from events.models import Event, EventRSVP, Ticket

EVENT_HAS_TICKETS_MESSAGE = _("This event has tickets and cannot be deleted. Cancel the event instead.")
SERIES_HAS_TICKETS_MESSAGE = _(
    "This series has events with tickets and cannot be deleted. Cancel those events instead."
)
ORGANIZATION_HAS_TICKETS_MESSAGE = _(
    "This organization has events with tickets and cannot be deleted. Cancel those events instead."
)
EVENT_HAS_RSVPS_MESSAGE = _("This event has RSVPs and cannot be deleted. Cancel the event instead.")
SERIES_HAS_RSVPS_MESSAGE = _(
    "This series has upcoming events with RSVPs and cannot be deleted. Cancel those events instead."
)


def sold_tickets(tickets: QuerySet[Ticket]) -> QuerySet[Ticket]:
    """The tickets of ``tickets`` that are not PENDING (ACTIVE, CHECKED_IN, CANCELLED): issued once, paid or free."""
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


def refuse_delete_with_rsvps(events: QuerySet[Event], message: Promise) -> None:
    """Raise ``EventHasRSVPsError(message)`` if an event of ``events`` that has not ended has a YES or MAYBE RSVP.

    Call it after ``lock_for_cascade_delete``. Lock order: Event -> ... -> DiscountCode (release) -> EventRSVP.
    All RSVP rows of the upcoming events are locked, not only the YES and MAYBE ones: a NO row could turn
    YES between the check and the delete. NO and null statuses do not block.

    Raises:
        EventHasRSVPsError: An event that has not ended has a YES or MAYBE RSVP.
    """
    rsvps = EventRSVP.objects.filter(event__in=events.filter(end__gt=timezone.now()))
    list(rsvps.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    if blocking_rsvps(events).exists():
        raise EventHasRSVPsError(str(message))


def blocking_rsvps(events: QuerySet[Event]) -> QuerySet[EventRSVP]:
    """The YES and MAYBE RSVPs of the events of ``events`` that have not ended: they block a delete (#1817)."""
    return EventRSVP.objects.filter(
        event__in=events.filter(end__gt=timezone.now()),
        status__in=[EventRSVP.RsvpStatus.YES, EventRSVP.RsvpStatus.MAYBE],
    )
