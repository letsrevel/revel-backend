"""Group tickets (#1770): the buyer's and staff's purchase notifications say it is a group."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, Payment, Ticket, TicketTier
from events.schema import TicketPurchaseItem
from events.service import guest as guest_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from notifications.enums import NotificationType
from notifications.signals.payment import _send_payment_confirmation
from notifications.signals.ticket import (
    _build_ticket_created_context,
    _build_ticket_updated_context,
    send_batch_ticket_created_notifications,
)
from notifications.utils import TELEGRAM_CAPTION_LIMIT, truncate_telegram_html

pytestmark = pytest.mark.django_db


@pytest.fixture
def event(organization: Organization) -> Event:
    """Open public event."""
    return Event.objects.create(
        organization=organization,
        name="Group Night",
        slug="group-night",
        event_type=Event.EventType.PUBLIC,
        start=timezone.now() + timedelta(days=7),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
        max_tickets_per_user=None,
        require_ticket_names=False,
    )


def _tier(event: Event, size: int) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=f"Tier{size}",
        price=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
        people_per_ticket=size,
        total_quantity=100 - (100 % size),
    )


def _contexts(
    event: Event, tier: TicketTier, user: RevelUser, names: list[str | None]
) -> dict[NotificationType, t.Any]:
    items = [TicketPurchaseItem(guest_name=n) for n in names]
    tickets = BatchTicketService(event, tier, user).create_batch(items=items)
    assert isinstance(tickets, list)
    with patch("notifications.signals.ticket.notify_org_staff") as staff_mock:
        with patch("notifications.signals.ticket.notification_requested.send") as send_mock:
            send_batch_ticket_created_notifications(tickets)
    assert send_mock.call_count == 1, "one purchase email per group"
    return {
        NotificationType.TICKET_CREATED: send_mock.call_args.kwargs["context"],
        NotificationType.STAFF_TICKET_CREATED: staff_mock.call_args.kwargs["context"],
    }


class TestGroupContext:
    def test_group_of_two_carries_size_and_names(self, event: Event, member_user: RevelUser) -> None:
        ctxs = _contexts(event, _tier(event, 2), member_user, ["Lead", "Friend"])
        for ctx in ctxs.values():
            assert ctx["group_size"] == 2
            assert ctx["group_member_names"] == ["Friend"]

    def test_unnamed_companions_are_left_out(self, event: Event, member_user: RevelUser) -> None:
        ctx = _contexts(event, _tier(event, 3), member_user, ["Lead", None, "Third"])[NotificationType.TICKET_CREATED]
        assert ctx["group_size"] == 3
        assert ctx["group_member_names"] == ["Third"]

    def test_names_are_collapsed_to_one_line(self, event: Event, member_user: RevelUser) -> None:
        ctx = _contexts(event, _tier(event, 2), member_user, ["Lead", "Ann\n\n- Status: Paid"])[
            NotificationType.TICKET_CREATED
        ]
        assert ctx["group_member_names"] == ["Ann - Status: Paid"]

    def test_single_ticket_has_no_group_keys(self, event: Event, member_user: RevelUser) -> None:
        for ctx in _contexts(event, _tier(event, 1), member_user, ["Solo"]).values():
            assert "group_size" not in ctx
            assert "group_member_names" not in ctx


class TestRendering:
    BASE: t.ClassVar[dict[str, t.Any]] = {
        "event_name": "Group Night",
        "tier_name": "Duo",
        "ticket_status": "active",
        "ticket_id": "abc",
        "event_url": "https://x.test/e",
        "event_start_formatted": "soon",
        "ticket_holder_name": "Lead",
        "ticket_holder_email": "l@x.test",
    }

    @pytest.mark.parametrize(
        "template",
        [
            "notifications/email/ticket_created.txt",
            "notifications/email/ticket_created.html",
            "notifications/in_app/ticket_created.md",
            "notifications/telegram/ticket_created.md",
            "notifications/email/staff_ticket_created.txt",
            "notifications/email/staff_ticket_created.html",
            "notifications/in_app/staff_ticket_created.md",
            "notifications/telegram/staff_ticket_created.md",
            "notifications/email/payment_confirmation.txt",
            "notifications/email/payment_confirmation.html",
            "notifications/in_app/payment_confirmation.md",
            "notifications/telegram/payment_confirmation.md",
            "notifications/email/ticket_updated.txt",
            "notifications/email/ticket_updated.html",
            "notifications/in_app/ticket_updated.md",
            "notifications/telegram/ticket_updated.md",
        ],
    )
    def test_group_is_mentioned_and_single_is_unchanged(self, template: str, member_user: RevelUser) -> None:
        def render(extra: dict[str, t.Any]) -> str:
            return render_to_string(template, {"user": member_user, "context": {**self.BASE, **extra}})

        group = render({"group_size": 2, "group_member_names": ["Friend"]})
        assert "Group ticket for 2 people" in group
        assert "Friend" in group
        single = render({})
        assert "Group ticket" not in single
        assert "Friend" not in single
        # an unnamed companion adds no "Other people" line
        assert "Other people" not in render({"group_size": 2, "group_member_names": []})


class TestGuestConfirmationLabel:
    def test_group_tier_label_and_single_tier_unchanged(self, event: Event) -> None:
        duo, solo = _tier(event, 2), _tier(event, 1)
        assert guest_service._cart_tier_name_summary([CartGroup(tier=solo, items=[])]) == "Tier1"
        label = guest_service._cart_tier_name_summary([CartGroup(tier=duo, items=[])])
        assert "Tier2" in label
        assert "group ticket for 2 people" in label


class TestPaymentAndActivationContext:
    """The online payment confirmation and the offline "activated" email say it is a group too."""

    def _lead(self, event: Event, user: RevelUser, size: int) -> Ticket:
        tier = _tier(event, size)
        tickets = BatchTicketService(event, tier, user).create_batch(
            items=[TicketPurchaseItem(guest_name=n) for n in ["Lead", "Friend", "Third"][:size]]
        )
        assert isinstance(tickets, list)
        return next(tk for tk in tickets if tk.group_id == tk.pk) if size > 1 else tickets[0]

    @pytest.mark.parametrize("size", [1, 2])
    def test_payment_confirmation(self, event: Event, member_user: RevelUser, size: int) -> None:
        lead = self._lead(event, member_user, size)
        payment = Payment.objects.create(
            ticket=lead,
            user=member_user,
            stripe_session_id="cs_group",
            status=Payment.PaymentStatus.SUCCEEDED,
            amount=Decimal("10.00"),
            platform_fee=Decimal("0.00"),
            currency="EUR",
        )
        with patch("notifications.signals.payment.notification_requested.send") as send_mock:
            _send_payment_confirmation(payment)
        ctx = send_mock.call_args.kwargs["context"]
        if size == 1:
            assert "group_size" not in ctx
        else:
            assert ctx["group_size"] == 2
            assert ctx["group_member_names"] == ["Friend"]

    @pytest.mark.parametrize("size", [1, 2])
    def test_activated_context_only(self, event: Event, member_user: RevelUser, size: int) -> None:
        lead = self._lead(event, member_user, size)
        lead.status = Ticket.TicketStatus.ACTIVE
        activated = _build_ticket_updated_context(lead, Ticket.TicketStatus.PENDING)
        assert activated["action"] == "activated"
        lead.status = Ticket.TicketStatus.CANCELLED
        cancelled = _build_ticket_updated_context(lead, Ticket.TicketStatus.ACTIVE)
        assert "group_size" not in cancelled
        if size == 1:
            assert "group_size" not in activated
        else:
            assert activated["group_size"] == 2
            assert activated["group_member_names"] == ["Friend"]


class TestSingleTicketCreatedContext:
    """The single-ticket path (buyer and staff copy) carries the group fields too."""

    @pytest.mark.parametrize("for_staff", [False, True])
    @pytest.mark.parametrize("size", [1, 2])
    def test_created_context(self, event: Event, member_user: RevelUser, size: int, for_staff: bool) -> None:
        tier = _tier(event, size)
        tickets = BatchTicketService(event, tier, member_user).create_batch(
            items=[TicketPurchaseItem(guest_name=n) for n in ["Lead", "Friend"][:size]]
        )
        assert isinstance(tickets, list)
        lead = next(tk for tk in tickets if tk.group_id in (None, tk.pk))
        ctx = _build_ticket_created_context(lead, for_staff=for_staff)
        if size == 1:
            assert "group_size" not in ctx
        else:
            assert ctx["group_size"] == 2
            assert ctx["group_member_names"] == ["Friend"]


class TestTelegramTruncation:
    @pytest.mark.parametrize(
        ("template", "status", "must_survive"),
        [
            ("ticket_created", "active", "Status:"),
            ("ticket_created", "pending", "Payment Instructions:"),
            ("ticket_updated", "active", "Status:"),
            ("staff_ticket_created", "active", "Ticket ID:"),
            ("payment_confirmation", "active", "Status:"),
        ],
    )
    def test_key_lines_survive_truncation_with_long_names(
        self, template: str, status: str, must_survive: str, member_user: RevelUser
    ) -> None:
        """The names come last, so a cut at the Telegram limit removes names and never the key lines."""
        ctx = {
            **TestRendering.BASE,
            "ticket_status": status,
            "manual_payment_instructions": "Pay by transfer",
            "group_size": 20,
            "group_member_names": ["N" * 50 + str(i) for i in range(19)],
        }
        message = render_to_string(f"notifications/telegram/{template}.md", {"user": member_user, "context": ctx})
        assert message.index("Other people") > message.index(must_survive)
        cut = truncate_telegram_html(message, 400, "…")
        assert len(message) > 400
        assert must_survive in cut
