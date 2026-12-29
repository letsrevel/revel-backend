"""The page behind the emailed link of the person of a ticket (#2072)."""

from datetime import timedelta

from django.conf import settings
from django.http import Http404

from events.models import Event, Ticket, TicketDayMember
from events.models.ticket_day_member import DAY_MEMBER_QR_PREFIX
from events.schema.day_member import (
    DayMemberPassSchema,
    DayMemberPassState,
)
from events.service import (
    day_member_email,
    day_member_files,
    day_member_service,
    day_member_texts,
)
from events.utils import get_event_timezone
from events.utils.pass_identity import PLACE_SHOWN_TO


def _pass_state(ticket: Ticket, row: TicketDayMember) -> DayMemberPassState:
    if (
        ticket.status == Ticket.TicketStatus.CANCELLED
        or ticket.event.status == Event.EventStatus.CANCELLED
        or row.state == TicketDayMember.State.CANCELLED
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
        Http404: The link is not valid.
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
    if event.visibility_flags.address_visibility in PLACE_SHOWN_TO:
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
    page.pdf_url = day_member_files.pdf_url(row)
    page.apple_wallet_url = day_member_files.apple_url(row)
    page.google_wallet_url = day_member_files.google_url(row)
    return page


def delete_by_link(token: str) -> None:
    """The person deletes their data.

    Args:
        token: The token of the link.

    Raises:
        Http404: The link is not valid.
        DayMemberConfirmedError: The person checked in.
    """
    if day_member_service.erase_by_token(token) is None:
        raise Http404
