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
