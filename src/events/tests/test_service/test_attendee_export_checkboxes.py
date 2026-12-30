"""The checkbox answers in the attendee Excel export (#2085). Each test reads the produced workbook back."""

import typing as t
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.workbook import Workbook

from accounts.models import RevelUser
from common.models import FileExport
from conftest import RevelUserFactory
from events.models import CheckboxAcceptance, Event, EventRSVP, Organization, Ticket, TicketDayMember, TicketTier
from events.service import checkbox_service
from events.service.export.attendee_export import _build_attendee_workbook, generate_attendee_export

pytestmark = pytest.mark.django_db

RULES = "I accept the rules."
PHOTOS = "Send me the photos."
STUDENT = "I am a student."
CUP = "I bring my own cup."
BASE_HEADERS = 17
YES, NO, NONE = "Accepted", "Not accepted", "No answer"

# (text, tier or None for event scope, accepted)
Entry = tuple[str, TicketTier | None, bool]


@pytest.fixture
def staff(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory()


@pytest.fixture
def org(staff: RevelUser) -> Organization:
    return Organization.objects.create(name="Box Org", slug="box-org", owner=staff)


def _event(org: Organization, slug: str) -> Event:
    return Event.objects.create(organization=org, name=slug, slug=slug, start=timezone.now(), status="open")


@pytest.fixture
def event(org: Organization) -> Event:
    return _event(org, "boxes")


def _tier(event: Event, name: str) -> TicketTier:
    return TicketTier.objects.create(event=event, name=name)


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return _tier(event, "Student")


@pytest.fixture
def other_tier(event: Event) -> TicketTier:
    return _tier(event, "Eco")


def _answer(
    event: Event,
    *entries: Entry,
    user: RevelUser,
    rsvp: EventRSVP | None = None,
    days_ago: int = 1,
) -> CheckboxAcceptance:
    row = checkbox_service.record_acceptance(
        user,
        [
            {
                "scope": "event" if tier is None else "tier",
                "event_id": str(event.pk if tier is None else tier.event_id),
                "tier_id": None if tier is None else str(tier.pk),
                "tier_name": "" if tier is None else tier.name,
                "text": text,
                "required": False,
                "accepted": accepted,
            }
            for text, tier, accepted in entries
        ],
        event=event,
        rsvp=rsvp,
        answered_at=timezone.now() - timedelta(days=days_ago),
    )
    assert row is not None
    return row


def _ticket(
    tier: TicketTier,
    user: RevelUser,
    name: str,
    row: CheckboxAcceptance | None = None,
    **fields: t.Any,
) -> Ticket:
    return Ticket.objects.create(
        event=tier.event,
        tier=tier,
        user=user,
        guest_name=name,
        status=Ticket.TicketStatus.ACTIVE,
        checkbox_acceptance=row,
        **fields,
    )


def _export(staff: RevelUser, event: Event) -> FileExport:
    return FileExport.objects.create(
        requested_by=staff,
        export_type=FileExport.ExportType.ATTENDEE_LIST,
        parameters={"event_id": str(event.pk)},
    )


def _workbook(staff: RevelUser, event: Event) -> Workbook:
    export = _export(staff, event)
    generate_attendee_export(export.pk)
    export.refresh_from_db()
    return load_workbook(BytesIO(export.file.read()))


def _answers_by_guest(wb: Workbook) -> dict[str, tuple[t.Any, ...]]:
    """The checkbox cells of each row, by guest name (by email for an RSVP)."""
    rows = wb["Attendees"].iter_rows(min_row=2, values_only=True)
    return {t.cast(str, row[9] or row[1]): row[BASE_HEADERS:] for row in rows}


def _table(wb: Workbook) -> list[tuple[t.Any, ...]]:
    """The rows of the Checkboxes sheet, without the header, up to the blank row."""
    rows: list[tuple[t.Any, ...]] = []
    for row in wb["Checkboxes"].iter_rows(min_row=2, values_only=True):
        if row[0] is None:
            break
        rows.append(row)
    return rows


def test_accepted_not_accepted_and_no_answer(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory()
    _ticket(tier, buyer, "Buyer", _answer(event, (RULES, None, True), (PHOTOS, None, False), user=buyer))
    _ticket(tier, revel_user_factory(), "Comp")

    wb = _workbook(staff, event)

    assert wb.sheetnames == ["Summary", "Attendees", "Checkboxes"]
    headers = [cell.value for cell in wb["Attendees"][1]]
    assert headers[0] == "Name" and headers[BASE_HEADERS - 1 :] == ["UTM Content", "Checkbox 1", "Checkbox 2"]
    assert _answers_by_guest(wb) == {"Buyer": (YES, NO), "Comp": (NONE, NONE)}
    assert _table(wb) == [("Checkbox 1", "Event", RULES), ("Checkbox 2", "Event", PHOTOS)]
    sheet = wb["Checkboxes"]
    assert [cell.value for cell in sheet[1]] == ["Checkbox", "Shown for", "Text"]
    assert sheet.auto_filter.ref == "A1:C3"
    assert sheet["C2"].alignment.wrap_text and sheet["C2"].alignment.vertical == "top"
    assert sheet["A4"].value is None
    assert str(sheet["A5"].value).startswith("The answers are those of the buyer")
    assert sheet.column_dimensions["A"].width < 20


def test_columns_are_ordered_event_first_then_oldest(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    """A text with several answers counts from its first answer, not from its last one."""
    for days_ago in (20, 2):
        buyer = revel_user_factory()
        row = _answer(event, ("Oldest.", None, True), user=buyer, days_ago=days_ago)
        _ticket(tier, buyer, f"D{days_ago}", row)
    guest = revel_user_factory()
    rsvp = EventRSVP.objects.create(event=event, user=guest, status=EventRSVP.RsvpStatus.YES)
    _answer(event, ("Oldest.", None, True), user=guest, rsvp=rsvp, days_ago=0)
    newer, older = revel_user_factory(), revel_user_factory()
    _ticket(tier, newer, "Newer", _answer(event, ("New.", None, True), user=newer, days_ago=1))
    row = _answer(event, (STUDENT, tier, True), ("Old.", None, True), ("Old two.", None, True), user=older, days_ago=9)
    _ticket(tier, older, "Older", row)

    wb = _workbook(staff, event)

    assert [r[2] for r in _table(wb)] == ["Oldest.", "Old.", "Old two.", "New.", STUDENT]


def test_a_cart_of_two_tiers_shows_only_the_tier_of_the_ticket(
    staff: RevelUser, event: Event, tier: TicketTier, other_tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory()
    row = _answer(event, (STUDENT, tier, True), (CUP, other_tier, False), user=buyer)
    _ticket(tier, buyer, "Student", row)
    _ticket(other_tier, buyer, "Eco", row)

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"Student": (YES, NONE), "Eco": (NONE, NO)}
    assert _table(wb) == [("Checkbox 1", "Ticket tier: Student", STUDENT), ("Checkbox 2", "Ticket tier: Eco", CUP)]


def test_all_tickets_of_a_purchase_show_the_answers_of_the_buyer(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    """As the staff detail does. The sheet says that the other person did not answer."""
    buyer = revel_user_factory()
    row = _answer(event, (RULES, None, True), user=buyer)
    _ticket(tier, buyer, "Ann", row)
    _ticket(tier, buyer, "Bob", row)

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"Ann": (YES,), "Bob": (YES,)}
    notes = " ".join(str(r[0]) for r in wb["Checkboxes"].iter_rows(values_only=True))
    assert "a ticket with the name of another person. That other person did not answer." in notes


def test_an_rsvp_uses_its_newest_answers(staff: RevelUser, event: Event, revel_user_factory: RevelUserFactory) -> None:
    user = revel_user_factory(email="rsvp@example.com")
    rsvp = EventRSVP.objects.create(event=event, user=user, status=EventRSVP.RsvpStatus.YES)
    _answer(event, ("An old text.", None, True), (RULES, None, True), user=user, rsvp=rsvp, days_ago=3)
    _answer(event, (RULES, None, False), user=user, rsvp=rsvp, days_ago=1)

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"rsvp@example.com": (NO,)}
    assert _table(wb) == [("Checkbox 1", "Event", RULES)]


def test_a_series_pass_ticket_shows_only_this_event(
    staff: RevelUser, org: Organization, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    second = _tier(_event(org, "second"), "Other night")
    buyer = revel_user_factory()
    row = _answer(event, (STUDENT, tier, True), (CUP, second, True), user=buyer)
    CheckboxAcceptance.objects.filter(pk=row.pk).update(
        event=None,
        answers=[
            *row.answers,
            {**row.answers[1], "scope": "event", "tier_id": None, "tier_name": "", "text": RULES},
        ],
    )
    _ticket(tier, buyer, "Holder", row)

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"Holder": (YES,)}
    assert _table(wb) == [("Checkbox 1", "Ticket tier: Student", STUDENT)]


def test_a_changed_text_is_a_new_column(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    first, later = revel_user_factory(), revel_user_factory()
    _ticket(tier, first, "First", _answer(event, ("Rules v1.", None, True), user=first, days_ago=5))
    _ticket(tier, later, "Later", _answer(event, ("Rules v2.", None, True), user=later, days_ago=1))

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"First": (YES, NONE), "Later": (NONE, YES)}
    assert [r[2] for r in _table(wb)] == ["Rules v1.", "Rules v2."]


def test_two_tiers_with_one_text_share_a_column(
    staff: RevelUser, event: Event, tier: TicketTier, other_tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    first, second = revel_user_factory(), revel_user_factory()
    _ticket(tier, first, "First", _answer(event, (CUP, tier, True), user=first))
    _ticket(other_tier, second, "Second", _answer(event, (CUP, other_tier, False), user=second))

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"First": (YES,), "Second": (NO,)}
    assert _table(wb) == [("Checkbox 1", "Ticket tier: Eco, Student", CUP)]


def test_one_text_on_event_and_tier_gives_two_columns(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory()
    _ticket(tier, buyer, "Buyer", _answer(event, (CUP, None, False), (CUP, tier, True), user=buyer))

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"Buyer": (NO, YES)}
    assert _table(wb) == [("Checkbox 1", "Event", CUP), ("Checkbox 2", "Ticket tier: Student", CUP)]


def test_only_the_lead_of_a_group_has_answers(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory()
    row = _answer(event, (RULES, None, True), user=buyer)
    lead = _ticket(tier, buyer, "Lead", row)
    Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
    _ticket(tier, buyer, "Companion", row, group_id=lead.pk)

    wb = _workbook(staff, event)

    assert _answers_by_guest(wb) == {"Lead": (YES,), "Companion": (NONE,)}
    notes = [r[0] for r in wb["Checkboxes"].iter_rows(values_only=True)]
    assert (
        'A group ticket has the answers on the row of the buyer only. The other people of the group have "No answer".'
        in notes
    )


def test_a_ticket_for_another_person_shows_the_answers_of_the_buyer(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    buyer = revel_user_factory(email="buyer@example.com")
    ticket = _ticket(tier, buyer, "", _answer(event, (RULES, None, True), user=buyer))
    TicketDayMember.objects.create(ticket=ticket, full_name="Other Person", email="other@example.com", code=uuid4())

    assert _answers_by_guest(_workbook(staff, event)) == {"buyer@example.com": (YES,)}


def test_organizer_text_is_neutralised(staff: RevelUser, event: Event, revel_user_factory: RevelUserFactory) -> None:
    tier = _tier(event, "Bad\x0bname")
    buyer = revel_user_factory()
    row = _answer(event, ("=1+1", None, True), ("\x0b=2+2", None, True), ("a\x01b\x1fc", tier, True), user=buyer)
    _ticket(tier, buyer, "Buyer", row)

    wb = _workbook(staff, event)

    assert wb.sheetnames == ["Summary", "Attendees", "Checkboxes"]
    assert [r[1:] for r in _table(wb)] == [("Event", "'=1+1"), ("Event", "'=2+2"), ("Ticket tier: Badname", "abc")]
    assert [wb["Checkboxes"][ref].data_type for ref in ("C2", "C3")] == ["s", "s"]


def test_a_long_text_is_whole(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    text = "word " * 1999 + "final"
    assert len(text) == 10_000
    buyer = revel_user_factory()
    _ticket(tier, buyer, "Buyer", _answer(event, (text, None, True), user=buyer))

    assert _table(_workbook(staff, event))[0][2] == text


def test_no_answers_gives_no_extra_sheet_or_column(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    _ticket(tier, revel_user_factory(), "Comp")
    EventRSVP.objects.create(event=event, user=revel_user_factory(), status=EventRSVP.RsvpStatus.YES)

    wb = _workbook(staff, event)

    assert wb.sheetnames == ["Summary", "Attendees"]
    assert [cell.value for cell in wb["Attendees"][1]] == [
        "Name",
        "Email",
        "Pronouns",
        "Type",
        "RSVP Status",
        "Ticket Tier",
        "Ticket Status",
        "Checked In",
        "Checked In At",
        "Guest Name",
        "Seat",
        "Payment",
        "Group",
        "UTM Source",
        "UTM Medium",
        "UTM Campaign",
        "UTM Content",
    ]


def test_query_count_does_not_grow_with_attendees(
    staff: RevelUser, event: Event, tier: TicketTier, revel_user_factory: RevelUserFactory
) -> None:
    def add_pair() -> None:
        buyer, guest = revel_user_factory(), revel_user_factory()
        _ticket(tier, buyer, f"G{buyer.pk}", _answer(event, (RULES, None, True), user=buyer))
        rsvp = EventRSVP.objects.create(event=event, user=guest, status=EventRSVP.RsvpStatus.YES)
        _answer(event, (RULES, None, True), user=guest, rsvp=rsvp)

    def count(attendees: int) -> int:
        export = _export(staff, event)
        with CaptureQueriesContext(connection) as queries:
            content = _build_attendee_workbook(export)
        cells = _answers_by_guest(load_workbook(BytesIO(content)))
        assert list(cells.values()) == [(YES,)] * attendees
        return len(queries.captured_queries)

    add_pair()
    two = count(2)
    add_pair()
    add_pair()

    assert count(6) == two
