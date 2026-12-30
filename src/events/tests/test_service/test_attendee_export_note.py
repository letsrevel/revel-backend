"""The buyer's note (#2116), the RSVP note and the typed pronouns of a guest (#2117) in the attendee export."""

import typing as t
from io import BytesIO

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import RevelUser
from common.models import FileExport
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, Organization, Ticket, TicketSaleSource, TicketTier
from events.service.export.attendee_export import _build_attendee_workbook

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory()


@pytest.fixture
def tier(staff: RevelUser) -> TicketTier:
    org = Organization.objects.create(name="Note Org", slug="note-org", owner=staff)
    event = Event.objects.create(organization=org, name="Notes", slug="notes", start=timezone.now(), status="open")
    return TicketTier.objects.create(event=event, name="Free", payment_method=TicketTier.PaymentMethod.FREE)


def _ticket(tier: TicketTier, user: RevelUser, name: str, **fields: str) -> Ticket:
    status = Ticket.TicketStatus.ACTIVE
    return Ticket.objects.create(event=tier.event, tier=tier, user=user, guest_name=name, status=status, **fields)


def _rsvp(event: Event, user: RevelUser, note: str) -> EventRSVP:
    return EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES, note=note)


def _export(staff: RevelUser, event: Event) -> tuple[dict[str, dict[str, t.Any]], dict[str, t.Any], int]:
    """The attendee rows by email and guest name, the summary, and the number of queries."""
    kind = FileExport.ExportType.ATTENDEE_LIST
    export = FileExport.objects.create(requested_by=staff, export_type=kind, parameters={"event_id": str(event.pk)})
    with CaptureQueriesContext(connection) as queries:
        content = _build_attendee_workbook(export)
    book = load_workbook(BytesIO(content))
    headers, *rows = book["Attendees"].iter_rows(values_only=True)
    cells: list[dict[str, t.Any]] = [dict(zip(map(str, headers), row, strict=True)) for row in rows]
    summary: dict[str, t.Any] = {str(row[0]): row[1] for row in book["Summary"].iter_rows(values_only=True)}
    return {str(row["Guest Name"] or row["Email"]): row for row in cells}, summary, len(queries)


def test_notes_of_tickets_and_rsvps(staff: RevelUser, tier: TicketTier, revel_user_factory: RevelUserFactory) -> None:
    buyer, guest = revel_user_factory(), revel_user_factory()
    _ticket(tier, buyer, "Ana", note="We arrive late.")
    _ticket(tier, buyer, "Bo", note="We arrive late.")
    _ticket(tier, buyer, "Cy")
    _rsvp(tier.event, guest, "I bring dessert.")

    rows, _, _ = _export(staff, tier.event)

    assert {name: row["Note"] for name, row in rows.items()} == {
        "Ana": "We arrive late.",
        "Bo": "We arrive late.",
        "Cy": None,
        guest.email: "I bring dessert.",
    }


def test_typed_text_is_neutralised(staff: RevelUser, tier: TicketTier, revel_user_factory: RevelUserFactory) -> None:
    guest = revel_user_factory()
    _ticket(tier, revel_user_factory(), "Ana", note="=1+1", guest_pronouns="=2+2")
    _rsvp(tier.event, guest, "=3+3")

    rows, _, _ = _export(staff, tier.event)

    assert (rows["Ana"]["Note"], rows["Ana"]["Pronouns"], rows[guest.email]["Note"]) == ("'=1+1", "'=2+2", "'=3+3")


def test_typed_pronouns_win_on_their_ticket_only(
    staff: RevelUser, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory(pronouns="she/her")
    _ticket(tier, buyer, "Ana", guest_pronouns="they/them")
    _ticket(tier, buyer, "Bo")

    rows, summary, _ = _export(staff, tier.event)

    assert (rows["Ana"]["Pronouns"], rows["Bo"]["Pronouns"]) == ("they/them", "she/her")
    assert summary["  she/her"] == 1 and "  they/them" not in summary  # the counts use the profiles


def test_an_unknown_holder_shows_only_what_is_on_the_ticket(
    staff: RevelUser, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory(pronouns="she/her")
    comp = TicketSaleSource.BOX_OFFICE_COMP
    _ticket(tier, buyer, "Ana", sale_source=comp, guest_pronouns="they/them")
    _ticket(tier, buyer, "Bo", sale_source=comp)

    rows, _, _ = _export(staff, tier.event)

    assert (rows["Ana"]["Pronouns"], rows["Bo"]["Pronouns"]) == ("they/them", None)


def test_no_query_for_each_row(staff: RevelUser, tier: TicketTier, revel_user_factory: RevelUserFactory) -> None:
    def add(name: str) -> None:
        _ticket(tier, revel_user_factory(), name, note="Hi", guest_pronouns="they/them")
        _rsvp(tier.event, revel_user_factory(), "Hello")

    add("Ana")
    first, _, few = _export(staff, tier.event)
    add("Bo")
    add("Cy")
    second, _, many = _export(staff, tier.event)

    assert (len(first), len(second)) == (2, 6)
    assert many == few
