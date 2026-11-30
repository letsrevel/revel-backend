"""Tests for series-pass cancellation.

Two behaviors under test:
1. A ticket materialized from a series pass can never be self-cancelled by its
   holder — ``_block_reason`` short-circuits with ``PART_OF_SERIES_PASS`` even
   when the tier itself allows user cancellation.
2. ``series_pass_service.cancel_held_pass`` lets an organizer cancel the whole
   pass at once: future, non-checked-in tickets are cancelled and refunded;
   checked-in and past-event tickets are left untouched.
"""

import re
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    Refund,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.models.ticket import CancellationBlockReason, CancellationSource
from events.service import cancellation_service
from events.service.series_pass_service import cancel_held_pass
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db


def _make_event(organization: Organization, event_series: EventSeries, name: str, slug: str, start: t.Any) -> Event:
    return Event.objects.create(
        organization=organization,
        name=name,
        slug=slug,
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        event_series=event_series,
        max_attendees=100,
        start=start,
        status=Event.EventStatus.OPEN,
        requires_ticket=True,
    )


def _make_tier(
    event: Event,
    name: str,
    payment_method: str = TicketTier.PaymentMethod.ONLINE,
    price: Decimal = Decimal("10.00"),
) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=name,
        price=price,
        currency="EUR",
        payment_method=payment_method,
    )


def _make_payment(ticket: Ticket, amount: Decimal, status: str = Payment.PaymentStatus.SUCCEEDED) -> Payment:
    return Payment.objects.create(
        ticket=ticket,
        user=ticket.user,
        stripe_session_id=f"cs_{ticket.id}",
        stripe_payment_intent_id=f"pi_{ticket.id}",
        amount=amount,
        platform_fee=Decimal("0.50"),
        currency="EUR",
        status=status,
    )


@pytest.fixture
def online_series_pass(event_series: EventSeries) -> SeriesPass:
    return SeriesPass.objects.create(
        event_series=event_series,
        name="Online Pass",
        price=Decimal("30.00"),
        pro_rata_discount=Decimal("5.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )


@pytest.fixture
def held_pass(online_series_pass: SeriesPass, revel_user: RevelUser) -> HeldSeriesPass:
    return HeldSeriesPass.objects.create(
        series_pass=online_series_pass,
        user=revel_user,
        price_paid=Decimal("20.00"),
        status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
    )


class TestSelfCancelGuard:
    """A pass ticket can never be self-cancelled, regardless of tier settings."""

    def test_quote_cancellation_blocks_pass_ticket_even_when_tier_allows_cancellation(
        self,
        organization: Organization,
        event_series: EventSeries,
        revel_user: RevelUser,
        held_pass: HeldSeriesPass,
    ) -> None:
        event = _make_event(organization, event_series, "Pass Event", "pass-event", timezone.now() + timedelta(days=5))
        tier = _make_tier(event, "Pass Tier")
        tier.allow_user_cancellation = True
        tier.save(update_fields=["allow_user_cancellation"])
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=revel_user,
            held_pass=held_pass,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name=revel_user.get_display_name(),
        )

        quote = cancellation_service.quote_cancellation(ticket, timezone.now())

        assert quote.can_cancel is False
        assert quote.reason == CancellationBlockReason.PART_OF_SERIES_PASS

    def test_cancel_ticket_by_user_raises_with_pass_reason(
        self,
        organization: Organization,
        event_series: EventSeries,
        revel_user: RevelUser,
        held_pass: HeldSeriesPass,
    ) -> None:
        event = _make_event(
            organization, event_series, "Pass Event 2", "pass-event-2", timezone.now() + timedelta(days=5)
        )
        tier = _make_tier(event, "Pass Tier 2")
        tier.allow_user_cancellation = True
        tier.save(update_fields=["allow_user_cancellation"])
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=revel_user,
            held_pass=held_pass,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name=revel_user.get_display_name(),
        )

        with pytest.raises(cancellation_service.CancellationBlocked) as info:
            cancellation_service.cancel_ticket_by_user(ticket, revel_user, reason="", now=timezone.now())

        assert info.value.reason == CancellationBlockReason.PART_OF_SERIES_PASS


class _PassSetup(t.NamedTuple):
    held_pass: HeldSeriesPass
    future_tickets: list[Ticket]
    future_tiers: list[TicketTier]
    future_amounts: list[Decimal]
    checked_in_ticket: Ticket
    checked_in_tier: TicketTier
    past_ticket: Ticket
    past_tier: TicketTier


@pytest.fixture
def online_pass_setup(
    organization: Organization,
    event_series: EventSeries,
    revel_user: RevelUser,
    held_pass: HeldSeriesPass,
) -> _PassSetup:
    """An ACTIVE online-paid pass with: 2 future active tickets (refundable),
    1 checked-in future ticket, and 1 past-event ticket — all online-paid.
    """
    now = timezone.now()
    future_events = [
        _make_event(organization, event_series, f"Future {i}", f"future-{i}", now + timedelta(days=i + 1))
        for i in range(2)
    ]
    future_amounts = [Decimal("8.00"), Decimal("12.00")]
    future_tiers = [_make_tier(event, f"Future Tier {i}") for i, event in enumerate(future_events)]
    future_tickets = []
    for event, tier, amount in zip(future_events, future_tiers, future_amounts):
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=revel_user,
            held_pass=held_pass,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name=revel_user.get_display_name(),
        )
        _make_payment(ticket, amount)
        tier.quantity_sold = 1
        tier.save(update_fields=["quantity_sold"])
        future_tickets.append(ticket)

    checked_in_event = _make_event(organization, event_series, "Checked In", "checked-in", now + timedelta(days=3))
    checked_in_tier = _make_tier(checked_in_event, "Checked In Tier")
    checked_in_ticket = Ticket.objects.create(
        event=checked_in_event,
        tier=checked_in_tier,
        user=revel_user,
        held_pass=held_pass,
        status=Ticket.TicketStatus.CHECKED_IN,
        checked_in_at=now,
        guest_name=revel_user.get_display_name(),
    )
    _make_payment(checked_in_ticket, Decimal("10.00"))
    checked_in_tier.quantity_sold = 1
    checked_in_tier.save(update_fields=["quantity_sold"])

    past_event = _make_event(organization, event_series, "Past", "past", now - timedelta(days=1))
    past_tier = _make_tier(past_event, "Past Tier")
    past_ticket = Ticket.objects.create(
        event=past_event,
        tier=past_tier,
        user=revel_user,
        held_pass=held_pass,
        status=Ticket.TicketStatus.ACTIVE,
        guest_name=revel_user.get_display_name(),
    )
    _make_payment(past_ticket, Decimal("10.00"))
    past_tier.quantity_sold = 1
    past_tier.save(update_fields=["quantity_sold"])

    return _PassSetup(
        held_pass=held_pass,
        future_tickets=future_tickets,
        future_tiers=future_tiers,
        future_amounts=future_amounts,
        checked_in_ticket=checked_in_ticket,
        checked_in_tier=checked_in_tier,
        past_ticket=past_ticket,
        past_tier=past_tier,
    )


class TestCancelHeldPassOnlinePaid:
    def test_future_tickets_cancelled_with_organizer_source_and_reason(
        self, online_pass_setup: _PassSetup, organization_owner_user: RevelUser
    ) -> None:
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            result = cancel_held_pass(
                online_pass_setup.held_pass, cancelled_by=organization_owner_user, reason="event dropped"
            )

        assert result.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        for ticket in online_pass_setup.future_tickets:
            ticket.refresh_from_db()
            assert ticket.status == Ticket.TicketStatus.CANCELLED
            assert ticket.cancellation_source == CancellationSource.ORGANIZER
            assert ticket.cancelled_by_id == organization_owner_user.id
            assert ticket.cancellation_reason == "event dropped"
            assert ticket.cancelled_at is not None

    def test_one_refund_per_future_payment_at_payment_amount(
        self, online_pass_setup: _PassSetup, organization_owner_user: RevelUser
    ) -> None:
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        # Only the two future, non-checked-in tickets are refunded.
        assert mock_create.call_count == 2
        refunded_amounts = sorted(call.kwargs["amount"] for call in mock_create.call_args_list)
        expected_amounts = sorted(int(amount * 100) for amount in online_pass_setup.future_amounts)
        assert refunded_amounts == expected_amounts

    def test_future_tiers_quantity_sold_decremented(
        self, online_pass_setup: _PassSetup, organization_owner_user: RevelUser
    ) -> None:
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        for tier in online_pass_setup.future_tiers:
            tier.refresh_from_db()
            assert tier.quantity_sold == 0

    def test_checked_in_and_past_tickets_untouched(
        self, online_pass_setup: _PassSetup, organization_owner_user: RevelUser
    ) -> None:
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        online_pass_setup.checked_in_ticket.refresh_from_db()
        assert online_pass_setup.checked_in_ticket.status == Ticket.TicketStatus.CHECKED_IN
        online_pass_setup.checked_in_tier.refresh_from_db()
        assert online_pass_setup.checked_in_tier.quantity_sold == 1

        online_pass_setup.past_ticket.refresh_from_db()
        assert online_pass_setup.past_ticket.status == Ticket.TicketStatus.ACTIVE
        online_pass_setup.past_tier.refresh_from_db()
        assert online_pass_setup.past_tier.quantity_sold == 1

        # No refund attempted for the checked-in or past-event ticket's payments.
        assert mock_create.call_count == 2

    def test_ticket_changed_during_stripe_is_left_untouched_and_logged(
        self, online_pass_setup: _PassSetup, organization_owner_user: RevelUser
    ) -> None:
        """A check-in that lands while Stripe refunds one pass ticket: it stays CHECKED_IN, the rest cancel."""
        changed, other = online_pass_setup.future_tickets
        changed_tier, other_tier = online_pass_setup.future_tiers

        def refund_and_check_in(**_: t.Any) -> MagicMock:
            Ticket.objects.filter(pk=changed.pk).update(status=Ticket.TicketStatus.CHECKED_IN)
            return MagicMock(id="re_x")

        with (
            patch("stripe.Refund.create", side_effect=refund_and_check_in),
            patch("events.service.series_pass_cancellation_service.logger") as log,
        ):
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        changed.refresh_from_db()
        other.refresh_from_db()
        assert changed.status == Ticket.TicketStatus.CHECKED_IN
        assert other.status == Ticket.TicketStatus.CANCELLED
        changed_tier.refresh_from_db()
        other_tier.refresh_from_db()
        assert changed_tier.quantity_sold == 1
        assert other_tier.quantity_sold == 0
        logged = [c for c in log.warning.call_args_list if c.args and c.args[0] == "cancel_rolled_back_after_refund"]
        assert [c.kwargs["ticket_id"] for c in logged] == [str(changed.pk)]


class TestCancelHeldPassCounters:
    def test_cancel_decrements_pass_quantity_sold_and_frees_repurchase(
        self, online_pass_setup: _PassSetup, online_series_pass: SeriesPass, organization_owner_user: RevelUser
    ) -> None:
        SeriesPass.objects.filter(pk=online_series_pass.pk).update(quantity_sold=1)

        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        online_series_pass.refresh_from_db()
        assert online_series_pass.quantity_sold == 0
        # The conditional unique constraint no longer blocks a re-purchase.
        new_held = HeldSeriesPass.objects.create(
            series_pass=online_series_pass,
            user=online_pass_setup.held_pass.user,
            price_paid=Decimal("20.00"),
            status=HeldSeriesPass.HeldSeriesPassStatus.PENDING,
        )
        assert new_held.pk != online_pass_setup.held_pass.pk

    def test_double_cancel_is_idempotent(
        self, online_pass_setup: _PassSetup, online_series_pass: SeriesPass, organization_owner_user: RevelUser
    ) -> None:
        # quantity_sold=2 (as if another holder exists) pins the no-double-decrement
        # assertion: with 1 the floor guard alone would mask a second decrement.
        SeriesPass.objects.filter(pk=online_series_pass.pk).update(quantity_sold=2)

        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)
            result = cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        assert result.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        # Second call is a no-op: no extra refunds, no double counter decrement.
        assert mock_create.call_count == 2
        online_series_pass.refresh_from_db()
        assert online_series_pass.quantity_sold == 1
        for tier in online_pass_setup.future_tiers:
            tier.refresh_from_db()
            assert tier.quantity_sold == 0

    def test_cancel_with_stale_instance_rechecks_status_under_lock(
        self, online_pass_setup: _PassSetup, online_series_pass: SeriesPass, organization_owner_user: RevelUser
    ) -> None:
        """Concurrent-cancel shape: the second caller holds a stale instance that still
        says ACTIVE, so it passes the unlocked fast-path check — the locked re-read
        must catch the committed CANCELLED and no-op (no second decrement/refunds)."""
        SeriesPass.objects.filter(pk=online_series_pass.pk).update(quantity_sold=2)
        stale = HeldSeriesPass.objects.select_related("series_pass", "user").get(pk=online_pass_setup.held_pass.pk)

        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_x"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)
            assert stale.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE  # stale in memory
            result = cancel_held_pass(stale, cancelled_by=organization_owner_user)

        assert result.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        assert mock_create.call_count == 2  # only the first call refunded
        online_series_pass.refresh_from_db()
        assert online_series_pass.quantity_sold == 1
        for tier in online_pass_setup.future_tiers:
            tier.refresh_from_db()
            assert tier.quantity_sold == 0


class TestCancelHeldPassOfflineTierRefund:
    def test_online_paid_pass_on_offline_tier_still_refunded(
        self,
        organization: Organization,
        event_series: EventSeries,
        revel_user: RevelUser,
        held_pass: HeldSeriesPass,
        organization_owner_user: RevelUser,
    ) -> None:
        """The Payment row, not the mapped tier's payment method, gates the refund."""
        event = _make_event(
            organization, event_series, "Offline Tier Event", "offline-tier-event", timezone.now() + timedelta(days=2)
        )
        tier = _make_tier(event, "Offline Tier", payment_method=TicketTier.PaymentMethod.OFFLINE)
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=revel_user,
            held_pass=held_pass,
            status=Ticket.TicketStatus.ACTIVE,
            guest_name=revel_user.get_display_name(),
        )
        _make_payment(ticket, Decimal("9.00"))

        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_offline_tier"
            cancel_held_pass(held_pass, cancelled_by=organization_owner_user)

        assert mock_create.call_count == 1
        assert mock_create.call_args.kwargs["amount"] == 900
        payment = Payment.objects.get(ticket=ticket)
        assert payment.stripe_refund_id == "re_offline_tier"


class TestCancelPendingOnlinePass:
    @pytest.fixture
    def pending_online_setup(
        self,
        organization: Organization,
        event_series: EventSeries,
        online_series_pass: SeriesPass,
        revel_user: RevelUser,
    ) -> tuple[HeldSeriesPass, Ticket, Payment]:
        organization.stripe_account_id = "acct_org_cancel"
        organization.save(update_fields=["stripe_account_id"])
        held_pass = HeldSeriesPass.objects.create(
            series_pass=online_series_pass,
            user=revel_user,
            price_paid=Decimal("20.00"),
            status=HeldSeriesPass.HeldSeriesPassStatus.PENDING,
            stripe_session_id="cs_pending_cancel",
        )
        event = _make_event(
            organization, event_series, "Pending Event", "pending-event", timezone.now() + timedelta(days=2)
        )
        tier = _make_tier(event, "Pending Tier")
        tier.quantity_sold = 1
        tier.save(update_fields=["quantity_sold"])
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=revel_user,
            held_pass=held_pass,
            status=Ticket.TicketStatus.PENDING,
            guest_name=revel_user.get_display_name(),
        )
        payment = Payment.objects.create(
            ticket=ticket,
            user=revel_user,
            stripe_session_id="cs_pending_cancel",
            amount=Decimal("20.00"),
            platform_fee=Decimal("0.50"),
            currency="EUR",
            status=Payment.PaymentStatus.PENDING,
        )
        return held_pass, ticket, payment

    def test_cancel_pending_pass_expires_stripe_session_with_connected_account(
        self,
        pending_online_setup: tuple[HeldSeriesPass, Ticket, Payment],
        organization_owner_user: RevelUser,
    ) -> None:
        held_pass, ticket, payment = pending_online_setup

        seen: list[list[str]] = []

        def _spy(*_: t.Any, **__: t.Any) -> None:
            seen.append(
                [m.group(1) for q in ctx.captured_queries if (m := re.search(r'FOR UPDATE OF "(\w+)"', q["sql"]))]
            )

        with (
            CaptureQueriesContext(connection) as ctx,
            patch("stripe.checkout.Session.expire", side_effect=_spy) as mock_expire,
            patch("stripe.Refund.create") as mock_refund,
        ):
            cancel_held_pass(held_pass, cancelled_by=organization_owner_user)

        mock_expire.assert_called_once_with("cs_pending_cancel", stripe_account="acct_org_cancel")
        mock_refund.assert_not_called()
        # Expired inside the transaction, before the SeriesPass, tier and ticket locks.
        assert len(seen) == 1
        assert set(seen[0]) == {"events_payment", "events_heldseriespass"}, seen[0]

        held_pass.refresh_from_db()
        assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        # Pending payment is failed so the expiry sweep can't double-release the tier.
        payment.refresh_from_db()
        assert payment.status == Payment.PaymentStatus.FAILED
        ticket.tier.refresh_from_db()
        assert ticket.tier.quantity_sold == 0

    def test_cancel_pending_pass_tolerates_already_expired_session(
        self,
        pending_online_setup: tuple[HeldSeriesPass, Ticket, Payment],
        organization_owner_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        held_pass, _, _ = pending_online_setup

        import stripe as stripe_module

        with (
            patch(
                "stripe.checkout.Session.expire",
                side_effect=stripe_module.error.InvalidRequestError("already expired", param=None),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            result = cancel_held_pass(held_pass, cancelled_by=organization_owner_user)

        assert result.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED


class TestCancelHeldPassFree:
    def test_free_pass_cancel_issues_no_refunds(
        self,
        organization: Organization,
        event_series: EventSeries,
        revel_user: RevelUser,
        organization_owner_user: RevelUser,
    ) -> None:
        now = timezone.now()
        free_pass = SeriesPass.objects.create(
            event_series=event_series,
            name="Free Pass",
            price=Decimal("0.00"),
            pro_rata_discount=Decimal("0.00"),
            currency="EUR",
            payment_method=TicketTier.PaymentMethod.FREE,
        )
        held_pass = HeldSeriesPass.objects.create(
            series_pass=free_pass,
            user=revel_user,
            price_paid=Decimal("0.00"),
            status=HeldSeriesPass.HeldSeriesPassStatus.ACTIVE,
        )
        events = [
            _make_event(organization, event_series, f"Free {i}", f"free-{i}", now + timedelta(days=i + 1))
            for i in range(2)
        ]
        tiers = [
            _make_tier(event, f"Free Tier {i}", payment_method=TicketTier.PaymentMethod.FREE, price=Decimal("0.00"))
            for i, event in enumerate(events)
        ]
        tickets = []
        for event, tier in zip(events, tiers):
            ticket = Ticket.objects.create(
                event=event,
                tier=tier,
                user=revel_user,
                held_pass=held_pass,
                status=Ticket.TicketStatus.ACTIVE,
                guest_name=revel_user.get_display_name(),
            )
            tier.quantity_sold = 1
            tier.save(update_fields=["quantity_sold"])
            tickets.append(ticket)

        with patch("stripe.Refund.create") as mock_create:
            result = cancel_held_pass(held_pass, cancelled_by=organization_owner_user)

        assert mock_create.call_count == 0
        assert result.status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
        for ticket in tickets:
            ticket.refresh_from_db()
            assert ticket.status == Ticket.TicketStatus.CANCELLED
            assert ticket.cancellation_source == CancellationSource.ORGANIZER
        for tier in tiers:
            tier.refresh_from_db()
            assert tier.quantity_sold == 0


class TestCancelHeldPassNotifications:
    """cancel_held_pass suppresses per-ticket floods and fires one SERIES_PASS_CANCELLED (#644)."""

    def test_cancel_sends_no_per_ticket_notifications(
        self,
        online_pass_setup: _PassSetup,
        organization_owner_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        per_ticket_types = {
            NotificationType.TICKET_CREATED,
            NotificationType.TICKET_UPDATED,
            NotificationType.TICKET_CANCELLED,
            NotificationType.TICKET_REFUNDED,
            NotificationType.STAFF_TICKET_CREATED,
            NotificationType.STAFF_TICKET_CANCELLED,
            NotificationType.STAFF_TICKET_REFUNDED,
        }
        with (
            patch("stripe.Refund.create") as mock_create,
            patch("notifications.signals.notification_requested.send") as mock_send,
            django_capture_on_commit_callbacks(execute=True),
        ):
            mock_create.return_value.id = "re_notif"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user, reason="test reason")

        offending_calls = [
            call for call in mock_send.call_args_list if call.kwargs["notification_type"] in per_ticket_types
        ]
        assert offending_calls == []

    def test_cancel_sends_one_series_pass_cancelled_to_holder_and_owner_with_correct_totals(
        self,
        online_pass_setup: _PassSetup,
        organization_owner_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        with (
            patch("stripe.Refund.create") as mock_create,
            django_capture_on_commit_callbacks(execute=True),
        ):
            mock_create.return_value.id = "re_notif"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user, reason="event dropped")

        holder = online_pass_setup.held_pass.user
        holder_notifications = list(
            Notification.objects.filter(user=holder, notification_type=NotificationType.SERIES_PASS_CANCELLED)
        )
        assert len(holder_notifications) == 1
        context = holder_notifications[0].context
        # Only the 2 future, non-checked-in, non-past tickets are cancelled/refunded.
        assert context["cancelled_ticket_count"] == 2
        assert context["refunded_total"] == "20.00"  # 8.00 + 12.00, see online_pass_setup
        assert context["reason"] == "event dropped"

        owner_notifications = Notification.objects.filter(
            user=organization_owner_user, notification_type=NotificationType.STAFF_SERIES_PASS_CANCELLED
        )
        assert owner_notifications.count() == 1

    def test_repeat_cancel_does_not_resend_notification(
        self,
        online_pass_setup: _PassSetup,
        organization_owner_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        with (
            patch("stripe.Refund.create") as mock_create,
            django_capture_on_commit_callbacks(execute=True),
        ):
            mock_create.return_value.id = "re_notif"
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)
            cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user)

        holder = online_pass_setup.held_pass.user
        assert (
            Notification.objects.filter(user=holder, notification_type=NotificationType.SERIES_PASS_CANCELLED).count()
            == 1
        )


def test_event_moved_to_the_future_during_refunds_is_not_cancelled_without_refund(
    online_pass_setup: _PassSetup, organization_owner_user: RevelUser
) -> None:
    """An organizer can move a past event into the future while the pass cancel calls Stripe.

    The candidate tickets are fixed before the Payment lock: a ticket outside that set must not be
    cancelled, because its Payment was never considered for a refund.
    """
    past_ticket = online_pass_setup.past_ticket
    moved = False

    def _refund_and_move_past_event(**_: t.Any) -> MagicMock:
        nonlocal moved
        if not moved:
            Event.objects.filter(pk=past_ticket.event_id).update(start=timezone.now() + timedelta(days=3))
            moved = True
        refund = MagicMock()
        refund.id = "re_moved"
        return refund

    with patch("stripe.Refund.create", side_effect=_refund_and_move_past_event):
        cancel_held_pass(online_pass_setup.held_pass, cancelled_by=organization_owner_user, reason="x")

    past_ticket.refresh_from_db()
    has_refund = Refund.objects.filter(payment__ticket=past_ticket).exists()
    assert past_ticket.status != Ticket.TicketStatus.CANCELLED or has_refund
    assert past_ticket.status != Ticket.TicketStatus.CANCELLED


def test_ticket_added_while_waiting_on_the_pass_lock_is_cancelled(
    online_pass_setup: _PassSetup,
    organization: Organization,
    event_series: EventSeries,
    organization_owner_user: RevelUser,
) -> None:
    """An extension can commit a free pass ticket after the candidate snapshot, before the pass lock.

    The cancel must still cancel it and give the tier capacity back.
    """
    held_pass = online_pass_setup.held_pass
    new_event = _make_event(organization, event_series, "Late link", "late-link", timezone.now() + timedelta(days=9))
    new_tier = _make_tier(new_event, "Late Tier")
    added: list[Ticket] = []

    def _add_ticket_at_payment_lock(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        if not added and '"events_payment"' in sql and "FOR UPDATE" in sql:
            added.append(
                Ticket.objects.create(
                    event=new_event,
                    tier=new_tier,
                    user=held_pass.user,
                    held_pass=held_pass,
                    status=Ticket.TicketStatus.ACTIVE,
                    price_paid=Decimal("0"),
                )
            )
            TicketTier.objects.filter(pk=new_tier.pk).update(quantity_sold=1)
        return execute(sql, params, many, context)

    with patch("stripe.Refund.create") as refund:
        refund.return_value.id = "re_late"
        with connection.execute_wrapper(_add_ticket_at_payment_lock):
            cancel_held_pass(held_pass, cancelled_by=organization_owner_user, reason="x")

    assert added, "the hook did not run"
    added[0].refresh_from_db()
    new_tier.refresh_from_db()
    assert added[0].status == Ticket.TicketStatus.CANCELLED
    assert new_tier.quantity_sold == 0


def test_paid_ticket_added_while_waiting_on_the_pass_lock_is_left_alone(
    online_pass_setup: _PassSetup,
    organization: Organization,
    event_series: EventSeries,
    organization_owner_user: RevelUser,
) -> None:
    """A ticket with a Payment that appears after the snapshot is not cancelled or refunded here; it is logged."""
    held_pass = online_pass_setup.held_pass
    new_event = _make_event(organization, event_series, "Late paid", "late-paid", timezone.now() + timedelta(days=9))
    new_tier = _make_tier(new_event, "Late Paid Tier")
    added: list[Ticket] = []

    def _add_paid_ticket_at_payment_lock(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        if not added and '"events_payment"' in sql and "FOR UPDATE" in sql:
            ticket = Ticket.objects.create(
                event=new_event,
                tier=new_tier,
                user=held_pass.user,
                held_pass=held_pass,
                status=Ticket.TicketStatus.ACTIVE,
            )
            added.append(ticket)
            _make_payment(ticket, Decimal("5.00"))
        return execute(sql, params, many, context)

    with (
        patch("stripe.Refund.create") as refund,
        patch("events.service.series_pass_cancellation_service.logger") as log,
    ):
        refund.return_value.id = "re_late_paid"
        with connection.execute_wrapper(_add_paid_ticket_at_payment_lock):
            cancel_held_pass(held_pass, cancelled_by=organization_owner_user, reason="x")

    assert added, "the hook did not run"
    added[0].refresh_from_db()
    assert added[0].status == Ticket.TicketStatus.ACTIVE
    assert not Refund.objects.filter(payment__ticket=added[0]).exists()
    assert refund.call_count == len(online_pass_setup.future_tickets)
    log.warning.assert_any_call(
        "series_pass_cancel_skipped_late_paid_ticket", ticket_id=str(added[0].pk), held_pass_id=str(held_pass.pk)
    )
