"""Group tickets (#1770, owner rule D11): what the schemas, emails and passes show for a group.

A group is N tickets of one buyer; the lead's id is every member's ``group_id``. The buyer gets one
purchase email per group, with the lead's PDF.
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


@pytest.mark.parametrize("schema", [UserTicketSchema, AdminTicketSchema])
def test_schemas_show_the_group_size_and_the_other_people_not_the_group_id(
    group: tuple[Ticket, list[Ticket]], schema: t.Any
) -> None:
    lead, companions = group
    assert "group_id" not in schema.model_fields

    # The same without the list annotation: one query for the unannotated group.
    for loaded in (Ticket.objects.full().get(pk=lead.pk), Ticket.objects.full().with_group_members().get(pk=lead.pk)):
        data = schema.from_orm(loaded)

        assert data.group_size == 3
        assert {m.id for m in data.group_members} == {c.pk for c in companions}
        assert {m.guest_name for m in data.group_members} == {c.guest_name for c in companions}


@pytest.mark.parametrize("schema", [UserTicketSchema, AdminTicketSchema])
def test_a_single_ticket_has_no_group_and_costs_no_query(
    event: Event,
    member_user: RevelUser,
    tier_factory: t.Any,
    schema: t.Any,
    django_assert_num_queries: t.Any,
) -> None:
    solo = Ticket.objects.create(
        event=event,
        user=member_user,
        tier=tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE),
        guest_name="S",
    )
    loaded = Ticket.objects.full().get(pk=solo.pk)

    with django_assert_num_queries(0):
        assert loaded.group_summary() == (None, [])
    data = schema.from_orm(loaded)
    assert data.group_size is None
    assert data.group_members == []


def test_group_summary_reads_the_group_once_per_instance(
    group: tuple[Ticket, list[Ticket]], django_assert_num_queries: t.Any
) -> None:
    """A PDF or pass is rendered, then hashed, from one instance: both must see the same names (#1770)."""
    lead, companions = group
    loaded = Ticket.objects.get(pk=lead.pk)

    with django_assert_num_queries(1):
        first = loaded.group_summary()
    Ticket.objects.filter(pk=companions[0].pk).update(guest_name="Renamed meanwhile")
    with django_assert_num_queries(0):
        assert loaded.group_summary() == first
    assert "Renamed meanwhile" in {m["guest_name"] for m in Ticket.objects.get(pk=lead.pk).group_summary()[1]}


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


def test_lead_email_carries_one_pdf(group: tuple[Ticket, list[Ticket]]) -> None:
    """A group is one ticket: the purchase email attaches the lead's PDF only, none per person."""
    lead, _ = group
    fake = MagicMock(side_effect=lambda ticket: ({"content_base64": "x", "mimetype": "application/pdf"}, b"x"))

    with patch.object(ticket_templates, "_generate_pdf_attachment", fake):
        attachments = ticket_templates._build_ticket_attachments(
            str(lead.id), str(lead.event_id), include_pdf=True, include_ics=False, include_pkpass=False
        )

    assert sorted(attachments) == ["ticket.pdf"]
    assert fake.call_count == 1
