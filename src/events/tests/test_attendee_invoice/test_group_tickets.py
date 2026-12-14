"""Group tickets (#1770, owner rule D10): one invoice line and one credit note line per group.

A group is N tickets of one buyer. The lead ticket's payment carries the group price; every companion
has its own 0.00 payment, which must not show on the invoice or the credit note.
"""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db.models import F

from accounts.models import RevelUser
from events.models import Event, Organization, Payment, Refund, Ticket, TicketTier
from events.service.attendee_invoice_service import generate_attendee_credit_note, generate_attendee_invoice
from events.tests.test_attendee_invoice._helpers import (
    MOCK_RENDER_PDF,
    MOCK_SEND_EMAIL,
    _create_payment,
    _default_billing_snapshot,
    _make_org_invoicing_ready,
)

pytestmark = pytest.mark.django_db

SESSION = "cs_group_1"


def _group_payments(user: RevelUser, event: Event, tier: TicketTier, size: int) -> tuple[Payment, list[Payment]]:
    """A lead payment of 100.00 and ``size - 1`` companion payments of 0.00, all in one checkout session."""
    lead = _create_payment(
        user=user,
        event=event,
        tier=tier,
        session_id=SESSION,
        buyer_billing_snapshot=_default_billing_snapshot(),
        guest_name="Lead",
    )
    Ticket.objects.filter(pk=lead.ticket_id).update(group_id=lead.ticket_id)
    companions: list[Payment] = []
    for n in range(size - 1):
        ticket = Ticket.objects.create(
            id=uuid.uuid4(), event=event, user=user, tier=tier, guest_name=f"Companion {n}", group_id=lead.ticket_id
        )
        companions.append(
            Payment.objects.create(
                ticket=ticket,
                user=user,
                stripe_session_id=SESSION,
                status=Payment.PaymentStatus.SUCCEEDED,
                amount=Decimal("0.00"),
                net_amount=Decimal("0.00"),
                vat_amount=Decimal("0.00"),
                vat_rate=Decimal("22.00"),
                platform_fee=Decimal("0.00"),
                currency="EUR",
                buyer_billing_snapshot=_default_billing_snapshot(),
            )
        )
    return lead, companions


@pytest.fixture
def group_tier(event: Event, event_ticket_tier: TicketTier) -> TicketTier:
    event.max_tickets_per_user = 10
    event.save(update_fields=["max_tickets_per_user"])
    event_ticket_tier.people_per_ticket = 3
    event_ticket_tier.save(update_fields=["people_per_ticket"])
    return event_ticket_tier


@pytest.fixture
def ready_org(organization: Organization) -> Organization:
    org = _make_org_invoicing_ready(organization)
    org.invoicing_mode = Organization.InvoicingMode.AUTO
    org.save()
    return org


class TestGroupInvoice:
    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_group_gets_one_invoice_line(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        group_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        """Three people, one line carrying the group price and naming the group size."""
        lead, companions = _group_payments(member_user, event, group_tier, 3)
        assert len(companions) == 2

        invoice = generate_attendee_invoice(SESSION)

        assert invoice is not None
        assert len(invoice.line_items) == 1
        line = invoice.line_items[0]
        assert Decimal(line["unit_price_gross"]) == Decimal("100.00")
        assert line["payment_id"] == str(lead.id)
        assert line["description"].endswith("(×3)")
        assert invoice.total_gross == Decimal("100.00")

    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_single_ticket_invoice_is_unchanged(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        event_ticket_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        _create_payment(
            user=member_user,
            event=event,
            tier=event_ticket_tier,
            session_id=SESSION,
            buyer_billing_snapshot=_default_billing_snapshot(),
        )

        invoice = generate_attendee_invoice(SESSION)

        assert invoice is not None
        assert len(invoice.line_items) == 1
        assert "(×" not in invoice.line_items[0]["description"]

    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_exempt_group_invoice_keeps_lines_and_reasons_aligned(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        group_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        """An exempt (E) group invoice builds: the exemption reasons zip with the lines, companions dropped."""
        ready_org.vat_rate = Decimal("0.00")
        ready_org.vat_exemption_reason = "Exempt under test law"
        ready_org.save()
        group_tier.vat_rate = Decimal("0.00")
        group_tier.save(update_fields=["vat_rate"])
        lead, _ = _group_payments(member_user, event, group_tier, 3)
        Payment.objects.filter(stripe_session_id=SESSION).update(
            vat_rate=Decimal("0.00"), vat_amount=Decimal("0.00"), net_amount=F("amount")
        )

        invoice = generate_attendee_invoice(SESSION)

        assert invoice is not None
        assert len(invoice.line_items) == 1


class TestGroupCreditNote:
    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_full_refund_of_lead_gives_one_line(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        group_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        lead, _ = _group_payments(member_user, event, group_tier, 3)
        assert generate_attendee_invoice(SESSION) is not None
        row = Refund.objects.create(
            payment=lead,
            amount=Decimal("100.00"),
            currency="EUR",
            status=Refund.RefundStatus.SUCCEEDED,
            source=Refund.Source.ORGANIZER_API,
        )

        cn = generate_attendee_credit_note(SESSION, [lead.id], refund_ids=[row.id])

        assert cn is not None
        assert len(cn.line_items) == 1
        assert cn.amount_gross == Decimal("100.00")

    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_companion_payments_add_no_credit_line(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        group_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        """The payment-keyed path credits the whole group as one line, whichever payments it is given."""
        lead, companions = _group_payments(member_user, event, group_tier, 3)
        assert generate_attendee_invoice(SESSION) is not None

        cn = generate_attendee_credit_note(SESSION, [lead.id, *(c.id for c in companions)])

        assert cn is not None
        assert len(cn.line_items) == 1
        assert cn.amount_gross == Decimal("100.00")

    @patch(MOCK_RENDER_PDF, return_value=b"fake-pdf")
    @patch(MOCK_SEND_EMAIL)
    def test_companion_refund_row_adds_no_credit_line(
        self,
        mock_email: t.Any,
        mock_pdf: t.Any,
        ready_org: Organization,
        event: Event,
        group_tier: TicketTier,
        member_user: RevelUser,
    ) -> None:
        """The refund-row path leaves a companion's row out as well."""
        lead, companions = _group_payments(member_user, event, group_tier, 2)
        assert generate_attendee_invoice(SESSION) is not None
        rows = [
            Refund.objects.create(
                payment=payment,
                amount=payment.amount,
                currency="EUR",
                status=Refund.RefundStatus.SUCCEEDED,
                source=Refund.Source.ORGANIZER_API,
            )
            for payment in (lead, *companions)
        ]

        cn = generate_attendee_credit_note(SESSION, [lead.id, companions[0].id], refund_ids=[r.id for r in rows])

        assert cn is not None
        assert len(cn.line_items) == 1
