"""What a ticket file (PDF, Apple pass, Google Wallet pass) shows about its holder (#2072)."""

import dataclasses
import typing as t

from django.conf import settings

from events.models import ResourceVisibility, Ticket, TicketDayMember
from events.models.ticket_day_member import DAY_MEMBER_QR_PREFIX
from events.utils.erased_holder import ticket_holder_name

# The address levels that a ticket opens. Never MEMBERS_ONLY or STAFF_ONLY: the person of a ticket is neither.
_SHOWN_TO_ATTENDEES = (ResourceVisibility.PRIVATE, ResourceVisibility.ATTENDEES_ONLY)


def person_sees_address(ticket: Ticket) -> bool:
    """Whether the person of a ticket for another person may see the address of the event.

    As in ``Event.can_user_see_address``, only an ACTIVE or CHECKED_IN ticket opens an address for attendees.
    """
    visibility = ticket.event.visibility_flags.address_visibility
    if visibility in ResourceVisibility.publicly_accessible():
        return True
    return visibility in _SHOWN_TO_ATTENDEES and ticket.status in Ticket.ATTENDING_STATUSES


@dataclasses.dataclass(frozen=True, slots=True)
class PassIdentity:
    """The holder part of a ticket file. Everything else comes from the ticket."""

    qr_payload: str
    serial: str  # the pass serial number, the object id part and the printed id
    short_id: str
    holder_name: str  # the account that the PDF names as the buyer
    guest_name: str | None
    language: str
    show_address: t.Callable[[], bool]  # asked only when there is an address: it can query


def pass_identity(ticket: Ticket, person: TicketDayMember | None = None) -> PassIdentity:
    """The identity of the buyer's file, or of the file of the person of the ticket.

    A file for the person holds nothing about the buyer and nothing of the ticket id: its ids are the ids of
    the person row, and its QR code is their own code.

    Args:
        ticket: The ticket, with ``user`` and ``event`` loaded.
        person: The row of a waiting person. None for the buyer's own file.
    """
    event = ticket.event
    language = ticket.user.language or settings.LANGUAGE_CODE
    if person is None:
        return PassIdentity(
            qr_payload=str(ticket.id),
            serial=str(ticket.id),
            short_id=str(ticket.id)[:8].upper(),
            holder_name=ticket_holder_name(ticket),
            guest_name=ticket.guest_name,
            language=language,
            show_address=lambda: event.can_user_see_address(ticket.user),
        )
    return PassIdentity(
        qr_payload=f"{DAY_MEMBER_QR_PREFIX}{person.code}",
        serial=str(person.pk),
        short_id=str(person.pk)[:8].upper(),
        holder_name=person.full_name,
        guest_name=person.full_name,
        language=language,
        show_address=lambda: person_sees_address(ticket),
    )
