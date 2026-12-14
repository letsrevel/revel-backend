"""Group tickets (#1770, owner rule D11): what the schemas, emails and passes show for a group.

A group is N tickets of one buyer; the lead's id is every member's ``group_id``. The buyer gets one
purchase email per group (with one PDF per person), and a companion's pass never shows 0.00 as if free.
"""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Event, Payment, Ticket, TicketTier
from events.schema.ticket_detail import AdminTicketSchema, UserTicketSchema
from events.service.ticket_price import resolve_ticket_price
from notifications.enums import NotificationType
from notifications.service.templates import ticket_templates
from notifications.signals import payment as payment_signals
from notifications.signals.ticket import send_batch_ticket_created_notifications

pytestmark = pytest.mark.django_db


@pytest.fixture
def group(
    event: Event, member_user: RevelUser, tier_factory: t.Callable[..., TicketTier]
) -> tuple[Ticket, list[Ticket]]:
    """An offline group of three: the lead paid 90.00, the two companions are recorded at 0.00."""
    event.max_tickets_per_user = 10
    event.save(update_fields=["max_tickets_per_user"])
    tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("90.00"), people_per_ticket=3)
    lead = Ticket.objects.create(
        id=uuid.uuid4(),
        event=event,
        user=member_user,
        tier=tier,
        status=Ticket.TicketStatus.ACTIVE,
        guest_name="Lead",
        price_paid=Decimal("90.00"),
    )
    Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
    lead.refresh_from_db()
    companions = [
        Ticket.objects.create(
            event=event,
            user=member_user,
            tier=tier,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name=f"Companion {n}",
            price_paid=Decimal("0.00"),
            group_id=lead.pk,
        )
        for n in range(2)
    ]
    return lead, companions


def test_ticket_schemas_expose_group_id() -> None:
    assert "group_id" in UserTicketSchema.model_fields
    assert "group_id" in AdminTicketSchema.model_fields


@pytest.mark.parametrize("schema", [UserTicketSchema, AdminTicketSchema])
def test_serialized_group_id_is_the_leads_id_for_every_member(
    group: tuple[Ticket, list[Ticket]], schema: t.Any
) -> None:
    lead, companions = group

    for member in (lead, *companions):
        loaded = Ticket.objects.full().get(pk=member.pk)
        assert schema.from_orm(loaded).group_id == lead.pk


@pytest.mark.parametrize("schema", [UserTicketSchema, AdminTicketSchema])
def test_serialized_group_id_of_a_single_ticket_is_none(
    event: Event,
    member_user: RevelUser,
    tier_factory: t.Any,
    schema: t.Any,
) -> None:
    solo = Ticket.objects.create(
        event=event,
        user=member_user,
        tier=tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE),
        guest_name="S",
    )

    assert schema.from_orm(Ticket.objects.full().get(pk=solo.pk)).group_id is None


def test_companion_price_is_the_group_price(group: tuple[Ticket, list[Ticket]]) -> None:
    lead, companions = group

    assert resolve_ticket_price(lead) == (Decimal("90.00"), "EUR")
    for companion in companions:
        assert companion.price_paid == Decimal("0.00")
        assert resolve_ticket_price(companion) == (Decimal("90.00"), "EUR")


def test_single_ticket_price_is_unchanged(event: Event, member_user: RevelUser, tier_factory: t.Any) -> None:
    free = Ticket.objects.create(
        event=event,
        user=member_user,
        tier=tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE),
        guest_name="Solo",
        price_paid=Decimal("0.00"),
    )

    assert resolve_ticket_price(free) == (Decimal("0.00"), "EUR")


def test_group_purchase_sends_one_holder_email(group: tuple[Ticket, list[Ticket]]) -> None:
    lead, companions = group

    with patch("notifications.signals.ticket.notification_requested.send") as send_mock:
        send_batch_ticket_created_notifications([lead, *companions])

    holder_calls = [
        c for c in send_mock.call_args_list if c.kwargs["notification_type"] == NotificationType.TICKET_CREATED
    ]
    assert len(holder_calls) == 1
    assert holder_calls[0].kwargs["context"]["ticket_id"] == str(lead.id)


def test_companion_payment_sends_no_confirmation(group: tuple[Ticket, list[Ticket]]) -> None:
    lead, companions = group
    payments = [
        Payment.objects.create(
            ticket=ticket,
            user=ticket.user,
            stripe_session_id="cs_group",
            status=Payment.PaymentStatus.SUCCEEDED,
            amount=amount,
            platform_fee=Decimal("0.00"),
            currency="EUR",
        )
        for ticket, amount in ((lead, Decimal("90.00")), (companions[0], Decimal("0.00")))
    ]

    with patch("notifications.signals.payment.notification_requested.send") as send_mock:
        for payment in payments:
            payment_signals._send_payment_confirmation(payment)

    assert send_mock.call_count == 1
    assert send_mock.call_args.kwargs["context"]["ticket_id"] == str(lead.id)


def test_lead_email_carries_one_pdf_per_person(group: tuple[Ticket, list[Ticket]]) -> None:
    lead, _ = group
    fake = MagicMock(side_effect=lambda ticket: ({"content_base64": "x", "mimetype": "application/pdf"}, b"x"))

    with patch.object(ticket_templates, "_generate_pdf_attachment", fake):
        attachments = ticket_templates._build_ticket_attachments(
            str(lead.id), str(lead.event_id), include_pdf=True, include_ics=False, include_pkpass=False
        )

    assert sorted(attachments) == ["ticket-2.pdf", "ticket-3.pdf", "ticket.pdf"]


def test_companion_email_carries_only_its_own_pdf(group: tuple[Ticket, list[Ticket]]) -> None:
    _, companions = group
    fake = MagicMock(side_effect=lambda ticket: ({"content_base64": "x", "mimetype": "application/pdf"}, b"x"))

    with patch.object(ticket_templates, "_generate_pdf_attachment", fake):
        attachments = ticket_templates._build_ticket_attachments(
            str(companions[0].id),
            str(companions[0].event_id),
            include_pdf=True,
            include_ics=False,
            include_pkpass=False,
        )

    assert sorted(attachments) == ["ticket.pdf"]
