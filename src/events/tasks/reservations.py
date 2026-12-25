"""Release of unpaid reservations after an event cancel, and expiry of the checkouts of banned buyers."""

from uuid import UUID

from celery import shared_task
from django.db import OperationalError

from events.models import Event, Ticket
from events.service import banned_buyers, reservation_release

# Short retries after a deadlock or a dropped connection: seconds, with exponential backoff.
_MAX_RETRIES = 5
_BACKOFF_MAX_SECONDS = 30


@shared_task(name="events.release_unpaid_reservations")
def release_unpaid_reservations(event_id: str) -> int:
    """Fan out one release job per PENDING ticket of a cancelled event; return the number of jobs."""
    if not Event.objects.filter(pk=event_id, status=Event.EventStatus.CANCELLED).exists():
        return 0
    ticket_ids = list(
        Ticket.objects.filter(event_id=event_id, status=Ticket.TicketStatus.PENDING).values_list("pk", flat=True)
    )
    for ticket_id in ticket_ids:
        release_unpaid_reservation.delay(str(ticket_id))
    return len(ticket_ids)


@shared_task(
    name="events.release_unpaid_reservation",
    autoretry_for=(OperationalError,),
    retry_backoff=1,
    retry_backoff_max=_BACKOFF_MAX_SECONDS,
    max_retries=_MAX_RETRIES,
)
def release_unpaid_reservation(ticket_id: str) -> None:
    """Release one PENDING ticket while its event is still CANCELLED."""
    reservation_release.cancel_ticket_of_cancelled_event(ticket_id, cancelled_by=None, pending_only=True)


@shared_task(
    name="events.expire_checkouts_of_banned_buyers",
    autoretry_for=(OperationalError,),
    retry_backoff=1,
    retry_backoff_max=_BACKOFF_MAX_SECONDS,
    max_retries=_MAX_RETRIES,
)
def expire_checkouts_of_banned_buyers(organization_id: str) -> None:
    """Expire the open Stripe sessions of the organization's shut-out buyers."""
    banned_buyers.expire_checkouts_of_banned_buyers(UUID(organization_id))
