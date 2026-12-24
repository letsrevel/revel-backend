"""STAFF_BANNED_BUYER_PAID: sender, recipients and rendering on every channel."""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventSeries, HeldSeriesPass, Organization, Payment, SeriesPass, Ticket, TicketTier
from notifications.context_schemas import validate_notification_context
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from notifications.signals import payment as payment_signals
from notifications.tests.test_1913_staff_recipient_permissions import TICKET_PERM, _make_staff

pytestmark = pytest.mark.django_db

SEND = "notifications.signals.notification_requested.send"
TYPE = NotificationType.STAFF_BANNED_BUYER_PAID


@pytest.fixture
def other_event(organization: Organization, public_event: Event) -> Event:
    """A second event of the same organization."""
    return Event.objects.create(
        organization=organization,
        name="Other Event",
        slug="other-event",
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        max_attendees=10,
        status="open",
        start=public_event.start,
        end=public_event.end,
    )


def _payment(event: Event, user: RevelUser, held_pass: HeldSeriesPass | None = None, **ticket: t.Any) -> Payment:
    tier = TicketTier.objects.create(
        event=event,
        name=f"Tier {uuid.uuid4().hex[:6]}",
        price=Decimal("10.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    instance = Ticket.objects.create(
        event=event,
        tier=tier,
        user=user,
        status=Ticket.TicketStatus.ACTIVE,
        held_pass=held_pass,
        **{"guest_name": "Sam Buyer", **ticket},
    )
    return Payment.objects.create(
        ticket=instance,
        user=user,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.00"),
        currency="EUR",
        status=Payment.PaymentStatus.SUCCEEDED,
        stripe_session_id=f"cs_test_{instance.id}",
    )


def _send(payments: list[Payment]) -> MagicMock:
    with patch(SEND) as send_mock:
        payment_signals.send_banned_buyer_paid(payments=payments)
    return send_mock


def _recipients(send_mock: MagicMock) -> list[uuid.UUID]:
    return [c.kwargs["user"].pk for c in send_mock.call_args_list]


def _context(send_mock: MagicMock) -> dict[str, t.Any]:
    context = dict(send_mock.call_args.kwargs["context"])
    validate_notification_context(TYPE, context)
    return context


def _bodies(user: RevelUser, context: dict[str, t.Any]) -> dict[str, str]:
    notification = Notification.objects.create(user=user, notification_type=TYPE, context=context)
    template = get_template(TYPE)
    return {
        "title": template.get_in_app_title(notification),
        "subject": template.get_email_subject(notification),
        "in_app": template.get_in_app_body(notification),
        "telegram": template.get_telegram_body(notification),
        "text": template.get_email_text_body(notification),
        "html": template.get_email_html_body(notification) or "",
    }


def test_one_notification_per_recipient_for_several_payments(
    organization: Organization, public_event: Event, member_user: RevelUser
) -> None:
    staff = _make_staff(organization, "staff@example.com", {TICKET_PERM: True})
    payments = [_payment(public_event, member_user), _payment(public_event, member_user)]

    send_mock = _send(payments)

    assert sorted(_recipients(send_mock)) == sorted([organization.owner_id, staff.pk])
    assert all(c.kwargs["notification_type"] == TYPE for c in send_mock.call_args_list)
    context = _context(send_mock)
    assert context["amount"] == "20.00"
    assert context["currency"] == "EUR"
    assert context["ticket_count"] == 2
    assert context["event_id"] == str(public_event.id)
    assert context["resolve_url"].endswith(
        f"/org/{organization.slug}/admin/events/{public_event.id}/tickets?search=member%40example.com"
    )
    assert "series_pass_name" not in context


def test_permission_is_required_on_every_event(
    organization: Organization, public_event: Event, other_event: Event, member_user: RevelUser
) -> None:
    allowed = _make_staff(organization, "allowed@example.com", {TICKET_PERM: True})
    without = _make_staff(organization, "without@example.com", {TICKET_PERM: False})
    partial = _make_staff(
        organization, "partial@example.com", {TICKET_PERM: True}, {other_event.id: {TICKET_PERM: False}}
    )

    recipients = _recipients(_send([_payment(public_event, member_user), _payment(other_event, member_user)]))

    assert allowed.pk in recipients
    assert without.pk not in recipients
    assert partial.pk not in recipients


def test_buyer_is_never_notified(organization: Organization, public_event: Event) -> None:
    buyer = _make_staff(organization, "buyer@example.com", {TICKET_PERM: True})

    recipients = _recipients(_send([_payment(public_event, buyer)]))

    assert recipients == [organization.owner_id]


def test_empty_list_sends_nothing() -> None:
    _send([]).assert_not_called()


def test_single_ticket_renders_on_all_channels(
    organization: Organization, public_event: Event, member_user: RevelUser
) -> None:
    context = _context(_send([_payment(public_event, member_user)]))

    bodies = _bodies(organization.owner, context)

    holder = context["ticket_holder_name"]
    assert bodies["title"] == f"Payment from a banned person: {holder} - {public_event.name}"
    assert bodies["subject"] == bodies["title"]
    for channel in ("in_app", "telegram", "text", "html"):
        body = bodies[channel]
        assert (
            f"A payment of 10.00 EUR for a ticket arrived from {holder}, who is banned from {organization.name}."
            in body
        )
        assert "The ticket is valid. You can keep it, or cancel it and refund the payment." in body
        assert "member@example.com" in body
        assert context["resolve_url"].split("?")[0] in body


def test_several_tickets_use_the_plural_text(
    organization: Organization, public_event: Event, member_user: RevelUser
) -> None:
    payments = [_payment(public_event, member_user), _payment(public_event, member_user)]

    body = _bodies(organization.owner, _context(_send(payments)))["text"]

    assert "A payment of 20.00 EUR for 2 tickets arrived from" in body
    assert "The tickets are valid. You can keep them, or cancel them and refund the payment." in body


def test_series_pass_renders_its_name(
    organization: Organization, public_event: Event, other_event: Event, member_user: RevelUser
) -> None:
    series_pass = SeriesPass.objects.create(
        event_series=EventSeries.objects.create(organization=organization, name="Series", slug="series"),
        name="Season Pass",
        price=Decimal("20.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    held_pass = HeldSeriesPass.objects.create(
        series_pass=series_pass,
        user=member_user,
        price_paid=Decimal("20.00"),
        status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
    )
    payments = [_payment(event, member_user, held_pass) for event in (public_event, other_event)]

    context = _context(_send(payments))

    assert context["series_pass_name"] == "Season Pass"
    bodies = _bodies(organization.owner, context)
    for channel in ("in_app", "telegram", "text", "html"):
        assert "for the series pass Season Pass arrived from" in bodies[channel]
        assert "The series pass is valid." in bodies[channel]


def test_guest_holder_renders(organization: Organization, public_event: Event, guest_user: RevelUser) -> None:
    context = _context(_send([_payment(public_event, guest_user)]))

    assert context["ticket_holder_name"]
    assert context["ticket_holder_email"] == guest_user.email
    assert guest_user.email in _bodies(organization.owner, context)["html"]


def test_erased_holder_shows_the_kept_name_and_email(
    organization: Organization, public_event: Event, member_user: RevelUser
) -> None:
    payment = _payment(public_event, member_user)
    RevelUser.objects.filter(pk=member_user.pk).update(erased_at=timezone.now(), email="erased@invalid.example")
    Ticket.objects.filter(pk=payment.ticket_id).update(guest_name="Kept Name", holder_email="kept@example.com")

    context = _context(_send([Payment.objects.get(pk=payment.pk)]))

    assert context["ticket_holder_name"] == "Kept Name"
    assert context["ticket_holder_email"] == "kept@example.com"
    bodies = _bodies(organization.owner, context)
    for channel in ("in_app", "text", "html"):
        assert "kept@example.com" in bodies[channel]
        assert "erased@invalid.example" not in bodies[channel]
