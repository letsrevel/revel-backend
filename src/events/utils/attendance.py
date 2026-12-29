"""Who attends an event, as a subquery of user ids (#2053)."""

from uuid import UUID

from django.db.models import QuerySet

from events.models.rsvp import EventRSVP
from events.models.ticket import Ticket


def attending_user_ids(event_id: UUID) -> QuerySet[Ticket, UUID]:
    """Ids of the users with an attending ticket or a YES RSVP for the event, each once.

    Use it as ``RevelUser.objects.filter(id__in=...)``. A join to tickets and RSVPs under one OR
    multiplies the rows. The result is a UNION: it takes no further ``filter()``.
    """
    # A UNION takes no ordering inside its parts, so drop the default ordering of each model.
    tickets = Ticket.objects.attending().filter(event_id=event_id).order_by().values_list("user_id", flat=True)
    rsvps = (
        EventRSVP.objects.filter(event_id=event_id, status=EventRSVP.RsvpStatus.YES)
        .order_by()
        .values_list("user_id", flat=True)
    )
    return tickets.union(rsvps)


def has_ticket_place(event_id: UUID, user_id: UUID) -> bool:
    """Whether the user holds a ticket that is not cancelled for the event."""
    tickets = Ticket.objects.filter(event_id=event_id, user_id=user_id)
    return tickets.exclude(status=Ticket.TicketStatus.CANCELLED).exists()


def has_yes_rsvp(event_id: UUID, user_id: UUID) -> bool:
    """Whether the user answered YES to the event."""
    return EventRSVP.objects.filter(event_id=event_id, user_id=user_id, status=EventRSVP.RsvpStatus.YES).exists()


def has_place(event_id: UUID, user_id: UUID) -> bool:
    """Whether the user already takes a place: a YES RSVP, or a ticket that is not cancelled.

    Wider than ``Ticket.objects.attending()`` on purpose: a held, unpaid PENDING ticket counts
    against capacity too, so this is not the same as "attending".
    """
    return has_ticket_place(event_id, user_id) or has_yes_rsvp(event_id, user_id)
