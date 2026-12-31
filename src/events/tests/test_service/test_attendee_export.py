"""Tests for attendee list Excel export service.

Tests cover:
- Excel content generation with tickets and RSVPs
- Summary sheet statistics (totals, checked-in count)
- Attendees sheet rows for tickets and RSVPs
- Empty attendees case
- Error handling (fail_export on exception)
"""

import typing as t
from io import BytesIO

import pytest
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import RevelUser
from common.models import FileExport
from conftest import RevelUserFactory
from events.models import (
    Event,
    EventRSVP,
    Organization,
    Ticket,
    TicketSaleSource,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
)
from events.service.export.attendee_export import generate_attendee_export
from events.service.export.formatting import sanitize_cell

pytestmark = pytest.mark.django_db


# --- Fixtures ---


@pytest.fixture
def export_user(revel_user_factory: RevelUserFactory) -> RevelUser:
    """User who requests the export."""
    return revel_user_factory(username="att_exporter")


@pytest.fixture
def org(export_user: RevelUser) -> Organization:
    """Test organization."""
    return Organization.objects.create(name="Attendee Org", slug="att-org", owner=export_user)


@pytest.fixture
def venue(org: Organization) -> Venue:
    """A venue for the event."""
    return Venue.objects.create(
        organization=org,
        name="Test Venue",
        address="123 Main St",
    )


@pytest.fixture
def att_event(org: Organization, venue: Venue) -> Event:
    """Event for attendee export."""
    return Event.objects.create(
        organization=org,
        name="Attendee Export Event",
        slug="att-export-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        start=timezone.now(),
        status="open",
        venue=venue,
    )


@pytest.fixture
def free_tier(att_event: Event) -> TicketTier:
    """Free ticket tier."""
    return TicketTier.objects.create(
        event=att_event,
        name="Free Tier",
        payment_method=TicketTier.PaymentMethod.FREE,
    )


@pytest.fixture
def ticket_user(revel_user_factory: RevelUserFactory) -> RevelUser:
    """A user who has a ticket."""
    return revel_user_factory(
        username="ticket_holder",
        email="ticket@example.com",
        first_name="Alice",
        last_name="Ticker",
        pronouns="she/her",
    )


@pytest.fixture
def rsvp_user(revel_user_factory: RevelUserFactory) -> RevelUser:
    """A user who RSVP'd."""
    return revel_user_factory(
        username="rsvp_user",
        email="rsvp@example.com",
        first_name="Bob",
        last_name="Rsvper",
        pronouns="he/him",
    )


@pytest.fixture
def active_ticket(att_event: Event, ticket_user: RevelUser, free_tier: TicketTier) -> Ticket:
    """An active ticket."""
    return Ticket.objects.create(
        event=att_event,
        user=ticket_user,
        tier=free_tier,
        status=Ticket.TicketStatus.ACTIVE,
        guest_name="Alice Ticker",
    )


@pytest.fixture
def checked_in_ticket(
    att_event: Event,
    revel_user_factory: RevelUserFactory,
    free_tier: TicketTier,
) -> Ticket:
    """A checked-in ticket."""
    user = revel_user_factory(
        username="checkedin", email="checkedin@example.com", first_name="Carol", last_name="Check"
    )
    ticket = Ticket.objects.create(
        event=att_event,
        user=user,
        tier=free_tier,
        status=Ticket.TicketStatus.CHECKED_IN,
        guest_name="Carol Check",
    )
    # Manually set checked_in_at since it's editable=False
    Ticket.objects.filter(pk=ticket.pk).update(checked_in_at=timezone.now())
    ticket.refresh_from_db()
    return ticket


@pytest.fixture
def rsvp_yes(att_event: Event, rsvp_user: RevelUser) -> EventRSVP:
    """A YES RSVP."""
    return EventRSVP.objects.create(
        event=att_event,
        user=rsvp_user,
        status=EventRSVP.RsvpStatus.YES,
    )


def _create_attendee_export(export_user: RevelUser, event: Event) -> FileExport:
    """Helper to create a FileExport for attendee list."""
    return FileExport.objects.create(
        requested_by=export_user,
        export_type=FileExport.ExportType.ATTENDEE_LIST,
        parameters={"event_id": str(event.id)},
    )


def _load_workbook_from_export(export: FileExport) -> t.Any:
    """Load the openpyxl workbook from a completed export."""
    export.refresh_from_db()
    content = export.file.read()
    return load_workbook(BytesIO(content))


# --- Summary Sheet Tests ---


class TestAttendeeExportSummary:
    """Tests for the Summary sheet content."""

    def test_summary_sheet_event_info(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        rsvp_yes: EventRSVP,
    ) -> None:
        """Summary sheet should contain event metadata."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_summary = wb["Summary"]
        summary = {row[0]: row[1] for row in ws_summary.iter_rows(values_only=True) if row[0]}

        assert summary["Event"] == "Attendee Export Event"
        assert summary["Venue"] == "Test Venue"
        assert summary["Organization"] == "Attendee Org"

    def test_summary_sheet_counts(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        checked_in_ticket: Ticket,
        rsvp_yes: EventRSVP,
    ) -> None:
        """Summary sheet should have correct attendee counts."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_summary = wb["Summary"]
        summary = {row[0]: row[1] for row in ws_summary.iter_rows(values_only=True) if row[0]}

        assert summary["Tickets"] == 2
        assert summary["RSVPs"] == 1
        assert summary["Total attendees"] == 3
        assert summary["Checked in"] == 1

        # Pronoun distribution
        assert summary["Total with pronouns"] == 3
        assert summary["Total without pronouns"] == 0


# --- Attendees Sheet Tests ---


class TestAttendeeExportAttendees:
    """Tests for the Attendees sheet content."""

    def test_attendees_sheet_headers(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
    ) -> None:
        """Attendees sheet should have proper headers."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        headers = [cell.value for cell in next(ws_att.iter_rows(min_row=1, max_row=1))]

        expected_headers = [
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
            "Note",
        ]
        assert headers == expected_headers

    def test_group_column_marks_group_members(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        free_tier: TicketTier,
    ) -> None:
        """Group members share a short group id (#1770); a single ticket and an RSVP leave it blank."""
        lead = Ticket.objects.create(
            event=att_event,
            user=active_ticket.user,
            tier=free_tier,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name="Lead",
        )
        Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
        Ticket.objects.create(
            event=att_event,
            user=active_ticket.user,
            tier=free_tier,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name="Companion",
            group_id=lead.pk,
        )
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        ws = _load_workbook_from_export(export)["Attendees"]
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        by_guest = {row[9]: row[12] for row in rows}
        assert by_guest["Lead"] == str(lead.pk)[:8]
        assert by_guest["Companion"] == str(lead.pk)[:8]
        assert by_guest["Alice Ticker"] in (None, "")

    def test_ticket_row_attribution_columns(
        self,
        export_user: RevelUser,
        att_event: Event,
        ticket_user: RevelUser,
        free_tier: TicketTier,
    ) -> None:
        """Campaign tags land in the four columns before the note; untagged tickets leave them blank (#922)."""
        Ticket.objects.create(
            event=att_event,
            user=ticket_user,
            tier=free_tier,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name="Tagged",
            attribution={"utm_source": "newsletter", "utm_campaign": "spring"},
        )
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        rows = list(wb["Attendees"].iter_rows(min_row=2, values_only=True))
        assert len(rows) == 1
        assert rows[0][-5:-1] == ("newsletter", None, "spring", None)

    def test_ticket_row_content(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        ticket_user: RevelUser,
    ) -> None:
        """A ticket with no sale source and no membership: the row shows the name and the pronouns."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        rows = list(ws_att.iter_rows(min_row=2, values_only=True))

        assert len(rows) == 1
        row = rows[0]

        # Name, email, pronouns
        assert "Alice" in str(row[0])  # Name
        assert row[1] == "ticket@example.com"  # Email
        assert row[2] == "she/her"  # Pronouns
        assert row[3] == "Ticket"  # Type
        assert row[5] == "Free Tier"  # Ticket Tier
        assert row[6] == "Active"  # Ticket Status
        assert row[7] == "No"  # Checked In
        assert row[9] == "Alice Ticker"  # Guest Name

    def test_checked_in_ticket_row(
        self,
        export_user: RevelUser,
        att_event: Event,
        checked_in_ticket: Ticket,
    ) -> None:
        """Checked-in tickets should show correct check-in status and timestamp."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        rows = list(ws_att.iter_rows(min_row=2, values_only=True))

        assert len(rows) == 1
        row = rows[0]
        assert row[6] == "Checked In"  # Ticket Status
        assert row[7] == "Yes"  # Checked In
        assert row[8] != ""  # Checked In At should have a value

    def test_rsvp_row_content(
        self,
        export_user: RevelUser,
        att_event: Event,
        rsvp_yes: EventRSVP,
        rsvp_user: RevelUser,
    ) -> None:
        """RSVP rows should show user info and attendance type 'rsvp'."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        rows = list(ws_att.iter_rows(min_row=2, values_only=True))

        assert len(rows) == 1
        row = rows[0]
        assert "Bob" in str(row[0])  # Name
        assert row[1] == "rsvp@example.com"  # Email
        assert row[2] == "he/him"  # Pronouns
        assert row[3] == "RSVP"  # Type
        assert row[4] == "Yes"  # RSVP Status
        # The remaining fields should be empty/None for RSVPs
        assert not row[5]  # Ticket Tier
        assert not row[6]  # Ticket Status

    def test_cancelled_tickets_excluded(
        self,
        export_user: RevelUser,
        att_event: Event,
        free_tier: TicketTier,
        revel_user_factory: RevelUserFactory,
    ) -> None:
        """Cancelled tickets should be excluded from the attendees list."""
        user = revel_user_factory(username="cancelled_user")
        Ticket.objects.create(
            event=att_event,
            user=user,
            tier=free_tier,
            status=Ticket.TicketStatus.CANCELLED,
            guest_name="Cancelled Guest",
        )

        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        rows = list(ws_att.iter_rows(min_row=2, values_only=True))

        assert len(rows) == 0

    def test_mixed_tickets_and_rsvps(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        rsvp_yes: EventRSVP,
    ) -> None:
        """Export should include both ticket holders and RSVP users."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_att = wb["Attendees"]
        rows = list(ws_att.iter_rows(min_row=2, values_only=True))

        assert len(rows) == 2
        attendance_types = [row[3] for row in rows]
        assert "Ticket" in attendance_types
        assert "RSVP" in attendance_types


# --- Empty Attendees Tests ---


class TestAttendeeExportEmpty:
    """Tests for export with no attendees."""

    def test_empty_event_produces_valid_excel(
        self,
        export_user: RevelUser,
        att_event: Event,
    ) -> None:
        """Export for an event with no tickets or RSVPs should still produce valid Excel."""
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        export.refresh_from_db()
        assert export.status == FileExport.ExportStatus.READY

        wb = _load_workbook_from_export(export)
        ws_summary = wb["Summary"]
        summary = {row[0]: row[1] for row in ws_summary.iter_rows(values_only=True) if row[0]}
        assert summary["Total attendees"] == 0
        assert summary["Tickets"] == 0
        assert summary["RSVPs"] == 0
        assert summary["Checked in"] == 0
        assert summary["Total with pronouns"] == 0
        assert summary["Total without pronouns"] == 0

        rows = list(wb["Attendees"].iter_rows(values_only=True))
        assert len(rows) == 1  # Only header row
        assert rows[0][0] == "Name"


# --- Error Handling Tests ---


class TestAttendeeExportErrorHandling:
    """Tests for error handling during attendee export generation."""

    def test_invalid_event_id_fails_export(self, export_user: RevelUser) -> None:
        """Export with a non-existent event_id should fail gracefully."""
        export = FileExport.objects.create(
            requested_by=export_user,
            export_type=FileExport.ExportType.ATTENDEE_LIST,
            parameters={"event_id": "00000000-0000-0000-0000-000000000099"},
        )

        with pytest.raises(Exception):
            generate_attendee_export(export.id)

        export.refresh_from_db()
        assert export.status == FileExport.ExportStatus.FAILED
        assert export.error_message is not None
        assert export.error_message.startswith("Export failed:")


# --- Event Without Venue Tests ---


class TestAttendeeExportNoVenue:
    """Tests for export when event has no venue."""

    def test_no_venue_shows_na(
        self,
        export_user: RevelUser,
        org: Organization,
    ) -> None:
        """Summary sheet should show 'N/A' for venue when event has no venue."""
        event_no_venue = Event.objects.create(
            organization=org,
            name="No Venue Event",
            slug="no-venue-event",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            start=timezone.now(),
            status="open",
        )

        export = _create_attendee_export(export_user, event_no_venue)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        ws_summary = wb["Summary"]
        summary = {row[0]: row[1] for row in ws_summary.iter_rows(values_only=True) if row[0]}
        assert summary["Venue"] == "N/A"


# --- Formula-injection hardening ---


class TestAttendeeExportCellSanitisation:
    """Attacker/organizer-controlled strings must land as inert text, never live formulas."""

    @pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r", "\n"])
    def test_sanitize_cell_neutralises_formula_prefixes(self, prefix: str) -> None:
        assert sanitize_cell(prefix + "cmd") == "'" + prefix + "cmd"

    def test_sanitize_cell_leaves_plain_values_alone(self) -> None:
        assert sanitize_cell("Alice") == "Alice"
        assert sanitize_cell("") == ""
        assert sanitize_cell(3) == 3
        assert sanitize_cell(None) is None
        assert sanitize_cell("two\nlines\tand a tab") == "two\nlines\tand a tab"

    @pytest.mark.parametrize("character", ["\x00", "\x08", "\x0b", "\x0c", "\x0e", "\x1f", "\ufffe", "\uffff"])
    def test_sanitize_cell_removes_unstorable_characters(self, character: str) -> None:
        assert sanitize_cell(f"A{character}B") == "AB"
        assert sanitize_cell(character) == ""
        assert sanitize_cell(f"{character}=1+1") == "'=1+1"

    @pytest.mark.parametrize("character", ["\x0b", "\uffff"])
    def test_unstorable_characters_do_not_fail_the_export(
        self, export_user: RevelUser, att_event: Event, active_ticket: Ticket, free_tier: TicketTier, character: str
    ) -> None:
        dirty = f"A{character}B"
        Ticket.objects.filter(pk=active_ticket.pk).update(guest_name=dirty)
        TicketTier.objects.filter(pk=free_tier.pk).update(name=dirty)
        RevelUser.objects.filter(pk=active_ticket.user_id).update(first_name=dirty, last_name="", pronouns=dirty)
        Event.objects.filter(pk=att_event.pk).update(name=dirty)
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        wb = _load_workbook_from_export(export)
        row = next(wb["Attendees"].iter_rows(min_row=2, values_only=True))
        assert (row[0], row[2], row[5], row[9]) == ("AB", "AB", "AB", "AB")
        summary = {r[0]: r[1] for r in wb["Summary"].iter_rows(values_only=True)}
        assert summary["Event"] == "AB"
        assert summary["  AB"] == 1

    def test_seat_label_is_sanitised(
        self, export_user: RevelUser, att_event: Event, venue: Venue, active_ticket: Ticket
    ) -> None:
        sector = VenueSector.objects.create(venue=venue, name="Floor")
        seat = VenueSeat.objects.create(sector=sector, label="=CMD()")
        Ticket.objects.filter(pk=active_ticket.pk).update(seat=seat, sector=sector)
        export = _create_attendee_export(export_user, att_event)

        generate_attendee_export(export.id)

        ws_att = _load_workbook_from_export(export)["Attendees"]
        row = next(ws_att.iter_rows(min_row=2, max_row=2))
        seat_cell = row[10]  # "Seat" column, right after "Guest Name"
        assert seat_cell.value == "'=CMD()"
        assert seat_cell.data_type != "f"


class TestAttendeeExportHolderMasking:
    """Holders known only through staff-originated rows show staff only what staff supplied."""

    def _rows(self, export_user: RevelUser, att_event: Event) -> dict[str, tuple[t.Any, ...]]:
        export = _create_attendee_export(export_user, att_event)
        generate_attendee_export(export.id)
        ws = _load_workbook_from_export(export)["Attendees"]
        return {row[1]: row for row in ws.iter_rows(min_row=2, values_only=True)}

    @pytest.mark.parametrize("source", [TicketSaleSource.BOX_OFFICE_COMP, TicketSaleSource.BOX_OFFICE_SALE])
    def test_box_office_holder_is_masked(
        self,
        export_user: RevelUser,
        att_event: Event,
        active_ticket: Ticket,
        ticket_user: RevelUser,
        source: TicketSaleSource,
    ) -> None:
        Ticket.objects.filter(pk=active_ticket.pk).update(sale_source=source, guest_name="Typed Name")
        row = self._rows(export_user, att_event)["ticket@example.com"]
        assert row[0] == "Typed Name"  # Name column: staff-typed name
        assert not row[2]  # Pronouns blanked
        assert row[9] == "Typed Name"  # Guest Name

    def test_summary_pronouns_exclude_masked_holder(
        self, export_user: RevelUser, att_event: Event, active_ticket: Ticket
    ) -> None:
        Ticket.objects.filter(pk=active_ticket.pk).update(sale_source=TicketSaleSource.BOX_OFFICE_COMP)
        export = _create_attendee_export(export_user, att_event)
        generate_attendee_export(export.id)
        summary = {
            r[0]: r[1] for r in _load_workbook_from_export(export)["Summary"].iter_rows(values_only=True) if r[0]
        }
        assert summary["Total with pronouns"] == 0

    def test_member_with_box_office_ticket_is_not_masked(
        self, export_user: RevelUser, att_event: Event, active_ticket: Ticket, ticket_user: RevelUser, org: Organization
    ) -> None:
        from events.models import OrganizationMember

        OrganizationMember.objects.create(organization=org, user=ticket_user)
        Ticket.objects.filter(pk=active_ticket.pk).update(
            sale_source=TicketSaleSource.BOX_OFFICE_COMP, guest_name="Typed Name"
        )
        row = self._rows(export_user, att_event)["ticket@example.com"]
        assert row[0] == "Alice Ticker"
        assert row[2] == "she/her"

    def test_staff_rsvp_is_masked_and_self_rsvp_is_not(
        self,
        export_user: RevelUser,
        att_event: Event,
        rsvp_user: RevelUser,
        revel_user_factory: RevelUserFactory,
    ) -> None:
        self_user = revel_user_factory(
            username="self_rsvp", email="self@example.com", first_name="Sam", last_name="Self", pronouns="xe/xem"
        )
        EventRSVP.objects.create(
            event=att_event, user=rsvp_user, status=EventRSVP.RsvpStatus.YES, source=EventRSVP.Source.STAFF
        )
        EventRSVP.objects.create(
            event=att_event, user=self_user, status=EventRSVP.RsvpStatus.YES, source=EventRSVP.Source.SELF
        )
        export = _create_attendee_export(export_user, att_event)
        generate_attendee_export(export.id)
        workbook = _load_workbook_from_export(export)
        rows = {row[1]: row for row in workbook["Attendees"].iter_rows(min_row=2, values_only=True)}
        staff_row, self_row = rows["rsvp@example.com"], rows["self@example.com"]
        assert not staff_row[0]  # Name blank
        assert not staff_row[2]  # Pronouns blank
        assert self_row[0] == "Sam Self"
        assert self_row[2] == "xe/xem"
        summary = {r[0]: r[1] for r in workbook["Summary"].iter_rows(values_only=True) if r[0]}
        assert summary["Total with pronouns"] == 1
