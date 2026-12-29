"""The pages behind the emailed links, and the change of the person of a ticket (#2072)."""

from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts.models import RevelUser
from events.day_member_errors import DayMemberConfirmedError, DayMemberNotAllowedError
from events.models import Event, Ticket, TicketDayMember
from events.models.ticket_day_member import DAY_MEMBER_QR_PREFIX
from events.schema.day_member import (
    DayMemberPassSchema,
    DayMemberPassState,
    DayMemberTicketSchema,
    DayMemberTicketsSchema,
)
from events.service import (
    day_member_buyer_token,
    day_member_email,
    day_member_rules,
    day_member_service,
    day_member_texts,
    day_member_view,
)
from events.utils import get_event_timezone


@transaction.atomic
def change_person(
    buyer: RevelUser, ticket_id: UUID, full_name: str, email: str, *, event_id: UUID | None = None
) -> Ticket:
    """Enter another person for a ticket, or correct the data. Lock order: the ticket, then the row.

    The same name and address changes nothing. A new person of an ACTIVE ticket gets the email.

    Args:
        buyer: The owner of the ticket.
        ticket_id: The ticket.
        full_name: The name as typed.
        email: The address.
        event_id: When set, the ticket must be for this event (the scope of a link).

    Returns:
        The locked ticket, with its ``event``. Reload it for a response.

    Raises:
        Http404: Not a ticket of this buyer (and event).
        DayMemberNotAllowedError: Not a ticket for another person, cancelled, or the event is over.
        DayMemberConfirmedError: The person checked in.
    """
    tickets = Ticket.objects.select_for_update(of=("self",)).select_related("event", "tier").filter(user=buyer)
    if event_id is not None:
        tickets = tickets.filter(event_id=event_id)
    ticket = get_object_or_404(tickets, pk=ticket_id)
    row = TicketDayMember.objects.select_for_update().filter(ticket=ticket).first()
    if row is None:
        raise DayMemberNotAllowedError()
    if ticket.status == Ticket.TicketStatus.CHECKED_IN:
        raise DayMemberConfirmedError()
    if (
        ticket.status == Ticket.TicketStatus.CANCELLED
        or ticket.event.status == Event.EventStatus.CANCELLED
        or ticket.event.end <= timezone.now()
    ):
        raise DayMemberNotAllowedError()
    full_name, email = day_member_rules.clean_person(full_name, email)
    if row.full_name == full_name and row.email.casefold() == email.casefold():
        return ticket
    day_member_rules.check_persons(
        buyer, ticket.event, [day_member_rules.PersonPosition(None, None, email)], exclude_ticket_id=ticket.pk
    )
    _row, changed = day_member_service.set_person(ticket, full_name, email)
    if changed and ticket.status == Ticket.TicketStatus.ACTIVE:
        day_member_email.queue_for_tickets([ticket])
    return ticket


def _ticket_entry(ticket: Ticket) -> DayMemberTicketSchema:
    day_member = day_member_view.for_buyer(ticket)
    assert day_member is not None  # the callers select tickets that have a person row
    return DayMemberTicketSchema(ticket_id=ticket.pk, tier_name=ticket.tier.name, day_member=day_member)


def _link_scope(token: str) -> tuple[RevelUser, UUID]:
    """The buyer and the event of a buyer page link; 404 when the link or the buyer is gone."""
    scope = day_member_buyer_token.resolve_buyer_token(token)
    if scope is None:
        raise Http404
    buyer_id, event_id = scope
    return get_object_or_404(RevelUser, pk=buyer_id, is_active=True), event_id


def buyer_page(token: str) -> DayMemberTicketsSchema:
    """The tickets for other people of one buyer and event.

    Args:
        token: The token of the link.

    Returns:
        The page, with the cancelled tickets too.

    Raises:
        Http404: The link is not valid.
    """
    buyer, event_id = _link_scope(token)
    event = get_object_or_404(Event.objects.select_related("organization", "city"), pk=event_id)
    tickets = (
        Ticket.objects.filter(user=buyer, event=event, day_member__isnull=False)
        .select_related("day_member", "tier", "event")
        .order_by("created_at", "pk")
    )
    return DayMemberTicketsSchema(
        event_name=event.name,
        event_start=event.start,
        event_timezone=get_event_timezone(event).key,
        organization_name=event.organization.name,
        organization_slug=event.organization.slug,
        tickets=[_ticket_entry(ticket) for ticket in tickets],
    )


def change_person_by_link(token: str, ticket_id: UUID, full_name: str, email: str) -> DayMemberTicketSchema:
    """``change_person`` for a buyer without a login: only tickets of the buyer and event of the link."""
    buyer, event_id = _link_scope(token)
    change_person(buyer, ticket_id, full_name, email, event_id=event_id)
    return _ticket_entry(Ticket.objects.select_related("day_member", "tier", "event").get(pk=ticket_id))


def _pass_state(ticket: Ticket, row: TicketDayMember) -> DayMemberPassState:
    if (
        ticket.status == Ticket.TicketStatus.CANCELLED
        or ticket.event.status == Event.EventStatus.CANCELLED
        or row.erased_reason == TicketDayMember.ErasedReason.CANCELLED
    ):
        return DayMemberPassState.CANCELLED
    if row.state == TicketDayMember.State.CONFIRMED:
        return DayMemberPassState.CONFIRMED
    if row.state == TicketDayMember.State.ERASED:
        return DayMemberPassState.DELETED
    return DayMemberPassState.WAITING


def person_page(token: str) -> DayMemberPassSchema:
    """The page of the person of a ticket. It only reads: mail scanners open links.

    Args:
        token: The token of the link.

    Returns:
        The page. Personal data, the code and the texts are set only in the state ``waiting``.

    Raises:
        Http404: The link is not valid, or the buyer entered another person.
    """
    found = day_member_service.resolve_token(token)
    if found is None:
        raise Http404
    row = TicketDayMember.objects.select_related(
        "ticket__user", "ticket__event__organization", "ticket__event__city", "ticket__tier__event__city"
    ).get(pk=found.pk)
    ticket = row.ticket
    event = ticket.event
    organization = event.organization
    page = DayMemberPassSchema(
        state=_pass_state(ticket, row),
        event_name=event.name,
        event_start=event.start,
        event_timezone=get_event_timezone(event).key,
        organization_name=organization.name,
        organization_slug=organization.slug,
        tier_name=ticket.tier.name,
    )
    if page.state != DayMemberPassState.WAITING:
        return page
    if event.visibility_flags.address_visibility in day_member_email.PLACE_SHOWN_TO:
        page.event_location = event.full_address() or None
        page.event_location_url = event.location_maps_url or None
    page.full_name = row.full_name
    page.email = row.email
    page.code = f"{DAY_MEMBER_QR_PREFIX}{row.code}"
    page.texts = day_member_texts.shown(row)
    page.data_notice = day_member_email.data_notice(row)
    page.organization_contact_email = day_member_email.contact_email_for(organization)
    closes_at = ticket.tier.effective_check_in_window()[1]
    page.delete_after = max(event.end, closes_at) + timedelta(hours=settings.DAY_MEMBER_RETENTION_HOURS)
    return page


@transaction.atomic
def delete_by_link(token: str) -> None:
    """The person deletes their data. A buyer without a login is told once, to enter another person.

    Args:
        token: The token of the link.

    Raises:
        Http404: The link is not valid, or the buyer entered another person.
        DayMemberConfirmedError: The person checked in.
    """
    found = day_member_service.resolve_token(token)
    if found is None:
        raise Http404
    # Read the state under the locks of ``erase_by_token``: of two requests at once, only one finds data.
    list(Ticket.objects.select_for_update().filter(pk=found.ticket_id).values_list("pk", flat=True))
    had_data = (
        TicketDayMember.objects.select_for_update().filter(pk=found.pk, state=TicketDayMember.State.WAITING).exists()
    )
    row = day_member_service.erase_by_token(token)
    if row is None:
        raise Http404
    ticket = row.ticket
    if had_data and ticket.status != Ticket.TicketStatus.CANCELLED and ticket.user.guest:
        day_member_email.queue_guest_buyer_link(row)
