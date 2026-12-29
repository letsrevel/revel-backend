"""Cancellation of a ticket that another person would use (#2072): the event walk and the email.

``day_member_service.cancel`` moves one row. ``events.tasks.day_member_cancellation`` runs what is here.
Lock order: the ticket first, then the row. Only row and event ids go to the broker and the logs.
"""

import typing as t
from itertools import batched
from uuid import UUID

from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import format_html

from common.models import SiteSettings
from common.utils import render_plain_text
from events.models import Event, Ticket, TicketDayMember
from events.service import day_member_copy as copy
from events.service import day_member_email, day_member_service
from events.utils import format_event_datetime

_CHUNK = 100


def queue_for_event(event_id: UUID) -> None:
    """Queue, for after the commit, the cancellation of the persons of a cancelled event."""

    def dispatch() -> None:
        from events.tasks.day_member_cancellation import cancel_day_members_of_event  # noqa: PLC0415  (cycle)

        cancel_day_members_of_event.delay(str(event_id))

    # A lost dispatch is a delay only: the door refuses a cancelled event, and the hourly task runs the walk again.
    transaction.on_commit(dispatch, robust=True)


def cancel_for_event(event_id: str) -> int:
    """Cancel each waiting person of an event that is still cancelled, chunk by chunk.

    Safe to run twice, and beside the refund sweep: a row leaves ``waiting`` only once, under its locks.

    Args:
        event_id: The event.

    Returns:
        The number of emails that are due.
    """
    waiting = (
        TicketDayMember.objects.filter(ticket__event_id=event_id, state=TicketDayMember.State.WAITING)
        .order_by("ticket_id")
        .values_list("ticket_id", flat=True)
    )
    due = 0
    for chunk in batched(list(waiting), _CHUNK):
        with transaction.atomic():
            ticket_ids = list(
                Ticket.objects.select_for_update()
                .filter(pk__in=chunk)
                .exclude(status=Ticket.TicketStatus.CHECKED_IN)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            if not Event.objects.filter(pk=event_id, status=Event.EventStatus.CANCELLED).exists():
                break  # opened again
            rows = TicketDayMember.objects.select_for_update().filter(ticket_id__in=ticket_ids).order_by("pk")
            due += sum(day_member_service.cancel(row) for row in rows)
    return due


def finish_cancelled_events() -> int:
    """Run the walk again for each cancelled event that still has waiting persons: its task was lost or failed.

    Returns:
        The number of emails that are due.
    """
    event_ids = (
        TicketDayMember.objects.filter(
            state=TicketDayMember.State.WAITING, ticket__event__status=Event.EventStatus.CANCELLED
        )
        .exclude(ticket__status=Ticket.TicketStatus.CHECKED_IN)
        .values_list("ticket__event_id", flat=True)
        .order_by("ticket__event_id")
        .distinct()
    )
    return sum(cancel_for_event(str(event_id)) for event_id in list(event_ids))


# --- The email ---


def row_to_email(row_id: str) -> TicketDayMember | None:
    """The row, only while its cancellation email is due and no worker claimed it."""
    return (
        TicketDayMember.objects.select_related("ticket__user", "ticket__event__organization", "ticket__event__city")
        .filter(pk=row_id, state=TicketDayMember.State.CANCELLED, emailed_at__isnull=False)
        .first()
    )


def claim(row_id: str) -> bool:
    """Take the one send of a row, before the send. ``emailed_at`` empty means taken."""
    return bool(
        TicketDayMember.objects.filter(
            pk=row_id, state=TicketDayMember.State.CANCELLED, emailed_at__isnull=False
        ).update(emailed_at=None, updated_at=timezone.now())
    )


def release_claim(row_id: str) -> None:
    """Give the claim back after a send that failed, for the retry."""
    now = timezone.now()
    TicketDayMember.objects.filter(pk=row_id, state=TicketDayMember.State.CANCELLED).update(
        emailed_at=now, updated_at=now
    )


@transaction.atomic
def erase_cancelled(row_id: UUID, ticket_id: UUID) -> None:
    """Delete the data of a cancelled row. Nothing happens if it is erased already."""
    list(Ticket.objects.select_for_update().filter(pk=ticket_id).values_list("pk", flat=True))
    row = TicketDayMember.objects.select_for_update().filter(pk=row_id, state=TicketDayMember.State.CANCELLED).first()
    if row is not None:
        day_member_service.erase(row, TicketDayMember.ErasedReason.CANCELLED)


def unsubscribe_header(row: TicketDayMember) -> str:
    """``List-Unsubscribe`` for a person without an account: the organizer, else the privacy page."""
    contact = day_member_email.contact_email_for(row.ticket.event.organization)
    if contact:
        return f"<mailto:{contact}>"
    return f"<{SiteSettings.get_solo().frontend_base_url.rstrip('/')}/legal/privacy>"


def render_cancellation_email(row: TicketDayMember) -> day_member_email.Message:
    """The email to the person. Call inside ``translation.override``.

    Args:
        row: A row from ``row_to_email``.
    """
    event = row.ticket.event
    organizer = event.organization.name
    intro = copy.CANCEL_INTRO_EVENT if event.status == Event.EventStatus.CANCELLED else copy.CANCEL_INTRO
    date = format_event_datetime(event.start, event)
    # The same words for the organizer and their contact as in the ticket email.
    controller = day_member_email.data_values(row)["controller"]
    context: dict[str, t.Any] = {
        "frontend_base_url": SiteSettings.get_solo().frontend_base_url.rstrip("/"),
        "intro": str(intro).format(event=event.name, date=date),
        "no_member": str(copy.CANCEL_NO_MEMBER).format(organizer=organizer),
        "deleted": copy.CANCEL_DELETED,
        "contact": str(copy.CANCEL_CONTACT).format(controller=controller),
    }
    html_context = context | {
        "intro_html": format_html(str(intro), event=format_html("<strong>{}</strong>", event.name), date=date)
    }
    return day_member_email.Message(
        subject=" ".join(str(copy.CANCEL_SUBJECT).format(event=event.name).split()),
        body=render_plain_text("events/emails/day_member_cancelled_body.txt", context),
        html_body=render_to_string("events/emails/day_member_cancelled_body.html", html_context),
    )
