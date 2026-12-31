"""API-level tests: the data export holds the person's own data and nothing about other people.

Each test calls ``POST /account/export-data`` and reads the ZIP that the request produced.
"""

from datetime import timedelta

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.http import export_via_api
from conftest import RevelUserFactory
from events.models import (
    AttendeeInvoice,
    Event,
    MembershipRecord,
    Organization,
    OrganizationOwnershipTransfer,
    OwnershipTransferStatus,
    PotluckItem,
    SkippedFiscalDocument,
    Ticket,
    TicketTier,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def subject(revel_user_factory: RevelUserFactory) -> RevelUser:
    """The person who asks for the export."""
    return revel_user_factory(
        username="subject@example.com",
        email="subject@example.com",
        first_name="Ada",
        last_name="Lovelace",
        preferred_name="Countess Ada",
    )


@pytest.fixture
def other(revel_user_factory: RevelUserFactory) -> RevelUser:
    """Another person, with marker values that must stay out of the export."""
    return revel_user_factory(
        username="marker-other@example.com",
        email="marker-other@example.com",
        first_name="Marker",
        last_name="Otherperson",
    )


@pytest.fixture
def event(organization: Organization) -> Event:
    start = timezone.now() + timedelta(days=7)
    return Event.objects.create(
        organization=organization, name="Export Event", slug="export-event", start=start, end=start + timedelta(hours=2)
    )


def test_claimed_potluck_item_keeps_the_note_only_for_its_creator(
    subject: RevelUser, other: RevelUser, event: Event
) -> None:
    def item(name: str, created_by: RevelUser | None, note: str) -> None:
        PotluckItem.objects.create(
            event=event,
            name=name,
            item_type=PotluckItem.ItemTypes.FOOD,
            note=note,
            created_by=created_by,
            assignee=subject,
        )

    item("Bread", other, "marker-note")
    item("Salad", None, "marker-orphan-note")
    item("Soup", subject, "my own note")

    data, raw = export_via_api(subject)

    rows = {row["name"]: row for row in data["potluck_items"]}
    assert set(rows) == {"Bread", "Salad", "Soup"}
    assert "note" not in rows["Bread"]
    assert "note" not in rows["Salad"]
    assert rows["Soup"]["note"] == "my own note"
    assert "created_by" not in rows["Soup"]
    assert "marker-note" not in raw
    assert "marker-orphan-note" not in raw


@pytest.mark.parametrize(
    ("guest_name", "kept"),
    [
        ("  ada   LOVELACE ", True),
        ("Ada", False),
    ],
)
def test_ticket_keeps_the_guest_name_only_when_it_is_the_holder(
    subject: RevelUser, event: Event, guest_name: str, kept: bool
) -> None:
    tier = TicketTier.objects.create(event=event, name="General")
    ticket = Ticket.objects.create(event=event, user=subject, tier=tier, guest_name=guest_name)

    data, _ = export_via_api(subject)

    (row,) = data["tickets"]
    assert row["id"] == str(ticket.id)
    assert row.get("guest_name") == (ticket.guest_name if kept else None)
    assert ("guest_name" in row) is kept


def test_ticket_has_the_note_and_the_typed_pronouns(subject: RevelUser, event: Event) -> None:
    tier = TicketTier.objects.create(event=event, name="General")
    Ticket.objects.create(event=event, user=subject, tier=tier, note="I bring my dog.", guest_pronouns="they/them")

    data, _ = export_via_api(subject)

    (row,) = data["tickets"]
    assert (row["note"], row["guest_pronouns"]) == ("I bring my dog.", "they/them")


def test_given_ownership_transfer_leaves_out_the_other_address(
    subject: RevelUser, other: RevelUser, organization: Organization
) -> None:
    transfer = OrganizationOwnershipTransfer.objects.create(
        organization=organization,
        status=OwnershipTransferStatus.COMPLETED,
        from_user=subject,
        from_user_email=subject.email,
        to_user=other,
        recipient_email=other.email,
        previous_owner_role=OrganizationOwnershipTransfer.PreviousOwnerRole.LEAVE,
    )

    data, raw = export_via_api(subject)

    (row,) = data["ownership_transfers_given"]
    assert row["id"] == str(transfer.id)
    assert row["from_user_email"] == subject.email
    assert "recipient_email" not in row
    assert other.email not in raw
    assert str(other.id) not in raw


@pytest.mark.parametrize(
    ("profile_name", "guest_name"),
    [
        ("Jos\u00e9 Lovelace", "Jose\u0301 Lovelace"),
        ("Countess Ada", ""),
    ],
    ids=["decomposed-accent", "blank"],
)
def test_ticket_keeps_accented_name_and_blank_value(
    subject: RevelUser, event: Event, profile_name: str, guest_name: str
) -> None:
    subject.username = "ada-l"
    subject.preferred_name = profile_name
    subject.save()
    tier = TicketTier.objects.create(event=event, name="General")
    Ticket.objects.create(event=event, user=subject, tier=tier, guest_name=guest_name)

    data, _ = export_via_api(subject)

    (row,) = data["tickets"]
    assert row["guest_name"] == guest_name


@pytest.mark.parametrize("full_name", ["ada lovelace", "subject@example.com"])
def test_register_entry_from_a_ticket_keeps_an_own_name(
    subject: RevelUser,
    organization: Organization,
    full_name: str,
) -> None:
    record = MembershipRecord.objects.create(
        organization=organization,
        user=subject,
        full_name=full_name,
        source=MembershipRecord.Source.TICKET,
        valid_from=timezone.now(),
    )

    data, _ = export_via_api(subject)

    (row,) = data["membership_records"]
    assert row["id"] == str(record.id)
    assert row.get("full_name") == full_name
    assert {"created_by", "invite_token", "duplicate_claimant"}.isdisjoint(row)


def test_skipped_fiscal_document_lines_leave_out_the_description(
    subject: RevelUser, organization: Organization
) -> None:
    document = SkippedFiscalDocument.objects.create(
        kind=SkippedFiscalDocument.Kind.INVOICE,
        reason_code=SkippedFiscalDocument.ReasonCode.B2B_E_INVOICING,
        policy_country="BE",
        reason="Peppol",
        organization=organization,
        user=subject,
        stripe_session_id="cs_skip",
        currency="EUR",
        total_gross="12.00",
        total_net="10.00",
        total_vat="2.00",
        line_items=[
            {"description": "Export Event — General — Marker Otherperson", "quantity": 1, "unit_price_gross": "12.00"}
        ],
    )

    data, raw = export_via_api(subject)

    (row,) = data["skipped_fiscal_documents"]
    assert row["id"] == str(document.id)
    assert row["line_items"] == [{"quantity": 1, "unit_price_gross": "12.00"}]
    assert "Marker Otherperson" not in raw


def test_register_entry_keeps_an_own_name_cut_to_the_column_width(
    subject: RevelUser, organization: Organization
) -> None:
    subject.preferred_name, subject.first_name, subject.last_name = "", "a" * 150, "b" * 150
    subject.save()
    full_name = subject.get_full_name()[:255]
    MembershipRecord.objects.create(
        organization=organization,
        user=subject,
        full_name=full_name,
        source=MembershipRecord.Source.TICKET,
        valid_from=timezone.now(),
    )

    data, _ = export_via_api(subject)

    (row,) = data["membership_records"]
    assert row["full_name"] == full_name


def test_invoice_shows_line_descriptions_and_pdf_only_once_issued(
    subject: RevelUser, organization: Organization, event: Event
) -> None:
    def invoice(number: str, status: str, issued: bool) -> None:
        AttendeeInvoice.objects.create(
            organization=organization,
            event=event,
            user=subject,
            stripe_session_id=f"cs_{number}",
            invoice_number=number,
            status=status,
            issued_at=timezone.now() if issued else None,
            total_gross="12.00",
            total_net="10.00",
            total_vat="2.00",
            vat_rate="20.00",
            currency="EUR",
            seller_name="Seller",
            buyer_name="Ada",
            line_items=[{"description": f"Line {number} — Marker Otherperson", "unit_price_gross": "12.00"}],
            pdf_file=ContentFile(b"%PDF", name=f"{number}.pdf"),
        )

    invoice("DRAFT-1", AttendeeInvoice.InvoiceStatus.DRAFT, issued=False)
    invoice("VOID-1", AttendeeInvoice.InvoiceStatus.CANCELLED, issued=False)
    invoice("INV-1", AttendeeInvoice.InvoiceStatus.ISSUED, issued=True)
    invoice("INV-2", AttendeeInvoice.InvoiceStatus.CANCELLED, issued=True)
    # A status the serializer does not name; update() skips the choices check.
    invoice("ODD-1", AttendeeInvoice.InvoiceStatus.DRAFT, issued=True)
    AttendeeInvoice.objects.filter(invoice_number="ODD-1").update(status="on_hold")

    data, _ = export_via_api(subject)

    rows = {row["invoice_number"]: row for row in data["attendee_invoices"]}
    for number in ("DRAFT-1", "VOID-1", "ODD-1"):
        assert rows[number]["line_items"] == [{"unit_price_gross": "12.00"}]
        assert "pdf_file" not in rows[number]
    for number in ("INV-1", "INV-2"):
        assert rows[number]["line_items"][0]["description"] == f"Line {number} — Marker Otherperson"
        assert rows[number]["pdf_file"]


def test_every_invoice_status_has_an_export_decision() -> None:
    """A new status counts as not issued until the export serializer names it."""
    assert set(AttendeeInvoice.InvoiceStatus) == {"draft", "issued", "cancelled"}
