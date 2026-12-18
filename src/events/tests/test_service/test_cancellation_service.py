"""Unit tests for cancellation_service.quote_cancellation and build_cancellation_preview."""

import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from events.models import Payment, Refund, Ticket, TicketTier
from events.models.ticket import CancellationBlockReason
from events.service.cancellation_service import (
    CancellationBlocked,
    CancellationNotOwner,
    StripeRefundFailed,
    build_cancellation_preview,
    cancel_ticket_by_user,
    quote_cancellation,
)

pytestmark = pytest.mark.django_db


def _policy(*tiers: tuple[int, str], flat_fee: str = "0") -> dict[str, t.Any]:
    return {
        "tiers": [{"hours_before_event": hours, "refund_percentage": pct} for hours, pct in tiers],
        "flat_fee": flat_fee,
    }


class TestQuoteCancellationBlockReasons:
    def test_already_cancelled(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
    ) -> None:
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled, status=Ticket.TicketStatus.CANCELLED)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is False
        assert result.reason == CancellationBlockReason.ALREADY_CANCELLED
        assert result.refund_amount == Decimal("0")

    def test_checked_in(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
    ) -> None:
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled, status=Ticket.TicketStatus.CHECKED_IN)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is False
        assert result.reason == CancellationBlockReason.CHECKED_IN

    def test_event_started(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
        event: t.Any,
    ) -> None:
        event.start = timezone.now() - timedelta(minutes=1)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is False
        assert result.reason == CancellationBlockReason.EVENT_STARTED

    def test_tier_not_permitting_cancellation(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_disabled: TicketTier,
        event: t.Any,
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        ticket = ticket_factory(tier=tier_online_with_cancellation_disabled)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is False
        assert result.reason == CancellationBlockReason.NOT_PERMITTED

    def test_past_deadline(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
    ) -> None:
        # Event starts in 10 hours, deadline is 24 hours before → we're past it.
        event.start = timezone.now() + timedelta(hours=10)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            allow_user_cancellation=True,
            cancellation_deadline_hours=24,
            refund_policy=_policy((0, "100")),
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=tier.refund_policy)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is False
        assert result.reason == CancellationBlockReason.PAST_DEADLINE


class TestQuoteCancellationRefundMath:
    def test_no_snapshot_means_zero_refund_but_can_cancel(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
        event: t.Any,
    ) -> None:
        # Snapshot = None → refund 0, cancellation still permitted.
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled, refund_policy_snapshot=None)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is True
        assert result.refund_amount == Decimal("0")

    def test_first_tier_branch(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        # 200 hours before event, tier at 168h=100% applies.
        event.start = timezone.now() + timedelta(hours=200)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((168, "100"), (48, "50"), (24, "25"))
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is True
        assert result.refund_amount == Decimal("40.00")

    def test_middle_tier_branch(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((168, "100"), (48, "50"), (24, "25"))
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        result = quote_cancellation(ticket, timezone.now())
        assert result.refund_amount == Decimal("20.00")

    def test_no_tier_matches_yields_zero_refund_still_cancellable(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=10)  # past all tiers
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((48, "50"), (24, "25"))
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is True
        assert result.refund_amount == Decimal("0")

    def test_flat_fee_floored_at_zero(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((48, "50"), flat_fee="100")  # base_refund < flat_fee
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        result = quote_cancellation(ticket, timezone.now())
        assert result.refund_amount == Decimal("0")

    def test_offline_tier_always_zero_refund(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((48, "100"))
        tier = tier_factory(
            allow_user_cancellation=True,
            payment_method=TicketTier.PaymentMethod.OFFLINE,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        result = quote_cancellation(ticket, timezone.now())
        assert result.can_cancel is True
        assert result.refund_amount == Decimal("0")

    def test_snapshot_authority_ignores_mutated_tier_policy(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        frozen_policy = _policy((48, "100"))
        tier = tier_factory(allow_user_cancellation=True, refund_policy=frozen_policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=frozen_policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        # Mutate the tier policy post-purchase to something worse.
        tier.refund_policy = _policy((48, "0"))
        tier.save(update_fields=["refund_policy"])
        result = quote_cancellation(ticket, timezone.now())
        assert result.refund_amount == Decimal("40.00")


def _minute_policy(*tiers: tuple[int, str]) -> dict[str, t.Any]:
    """A policy as stored since #1768: both unit keys per bracket."""
    return {
        "tiers": [
            {"minutes_before_event": m, "hours_before_event": m // 60, "refund_percentage": pct} for m, pct in tiers
        ],
        "flat_fee": "0",
    }


class TestMinutePrecision:
    """#1768: brackets and the cancellation deadline have minute precision."""

    CUT_OFF = 1110  # 18h30

    @pytest.fixture
    def policy(self) -> dict[str, t.Any]:
        return _minute_policy((self.CUT_OFF, "100"), (60, "50"))

    def _quote(
        self,
        minutes_before_start: float,
        policy: dict[str, t.Any],
        event: t.Any,
        tier_factory: t.Callable[..., TicketTier],
        ticket_factory: t.Callable[..., Ticket],
        payment_factory: t.Callable[..., t.Any],
    ) -> Decimal:
        now = timezone.now()
        event.start = now + timedelta(minutes=minutes_before_start)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        return quote_cancellation(ticket, now).refund_amount

    @pytest.mark.parametrize(
        ("minutes_before_start", "expected"),
        [(1110, "40.00"), (1111, "40.00"), (1109, "20.00"), (60, "20.00"), (59, "0")],
    )
    def test_bracket_at_minute_boundaries(
        self,
        minutes_before_start: int,
        expected: str,
        policy: dict[str, t.Any],
        event: t.Any,
        tier_factory: t.Callable[..., TicketTier],
        ticket_factory: t.Callable[..., Ticket],
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        refund = self._quote(minutes_before_start, policy, event, tier_factory, ticket_factory, payment_factory)
        assert refund == Decimal(expected)

    @pytest.mark.parametrize(
        ("hours_before_start", "expected"),
        [(48, "40.00"), (47.99, "20.00"), (200, "40.00"), (24, "20.00"), (23.99, "0")],
    )
    def test_legacy_hours_only_snapshot_keeps_its_refunds(
        self,
        hours_before_start: float,
        expected: str,
        event: t.Any,
        tier_factory: t.Callable[..., TicketTier],
        ticket_factory: t.Callable[..., Ticket],
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        legacy = _policy((48, "100"), (24, "50"))  # hours_before_event only, as stored before #1768
        refund = self._quote(hours_before_start * 60, legacy, event, tier_factory, ticket_factory, payment_factory)
        assert refund == Decimal(expected)

    def test_preview_window_ends_at_the_minute(
        self,
        policy: dict[str, t.Any],
        event: t.Any,
        tier_factory: t.Callable[..., TicketTier],
        ticket_factory: t.Callable[..., Ticket],
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        now = timezone.now()
        event.start = now + timedelta(days=5)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        preview = build_cancellation_preview(ticket, now)
        assert preview.windows[0].effective_until == event.start - timedelta(minutes=self.CUT_OFF)

    @pytest.mark.parametrize(
        ("minutes", "hours", "minutes_before_start", "reason", "deadline_minutes"),
        [
            (90, 1, 91, None, 90),  # columns in step (as every write path keeps them): minute precision counts
            (90, 1, 90, None, 90),
            (90, 1, 89, CancellationBlockReason.PAST_DEADLINE, 90),
            (None, 2, 121, None, 120),  # legacy row: hours only
            (None, 2, 119, CancellationBlockReason.PAST_DEADLINE, 120),
            (
                90,
                48,
                100,
                CancellationBlockReason.PAST_DEADLINE,
                2880,
            ),  # hours edited by the previous release: hours win
            (90, None, 1, None, 0),  # deadline cleared by the previous release: until the start
        ],
    )
    def test_deadline(
        self,
        minutes: int | None,
        hours: int | None,
        minutes_before_start: int,
        reason: CancellationBlockReason | None,
        deadline_minutes: int,
        event: t.Any,
        tier_factory: t.Callable[..., TicketTier],
        ticket_factory: t.Callable[..., Ticket],
    ) -> None:
        now = timezone.now()
        event.start = now + timedelta(minutes=minutes_before_start)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            allow_user_cancellation=True,
            cancellation_deadline_minutes=minutes,
            cancellation_deadline_hours=hours,
            refund_policy=_policy((0, "100")),
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=tier.refund_policy)
        result = quote_cancellation(ticket, now)
        assert result.reason == reason
        assert result.can_cancel is (reason is None)
        assert result.deadline == event.start - timedelta(minutes=deadline_minutes)


class TestBuildCancellationPreview:
    def test_three_tier_policy_produces_three_windows(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., t.Any],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=300)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = _policy((168, "100"), (48, "50"), (24, "25"), flat_fee="1")
        tier = tier_factory(allow_user_cancellation=True, refund_policy=policy)
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"))
        preview = build_cancellation_preview(ticket, timezone.now())
        assert preview.can_cancel is True
        assert [w.refund_percentage for w in preview.windows] == [Decimal("100"), Decimal("50"), Decimal("25")]
        # Flat fee subtracted on each window
        assert preview.windows[0].refund_amount == Decimal("39.00")
        assert preview.windows[1].refund_amount == Decimal("19.00")
        assert preview.windows[2].refund_amount == Decimal("9.00")

    def test_empty_policy_yields_empty_windows(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
    ) -> None:
        ticket = ticket_factory(
            tier=tier_online_with_cancellation_enabled,
            refund_policy_snapshot=None,
        )
        preview = build_cancellation_preview(ticket, timezone.now())
        assert preview.windows == []


class TestCancelTicketByUser:
    def test_wrong_user_raises_not_owner(
        self,
        ticket_factory: t.Callable[..., Ticket],
        nonmember_user: t.Any,
        tier_online_with_cancellation_enabled: TicketTier,
    ) -> None:
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled)
        with pytest.raises(CancellationNotOwner):
            cancel_ticket_by_user(ticket, nonmember_user, reason="", now=timezone.now())

    def test_block_reason_raises_cancellation_blocked(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_online_with_cancellation_enabled: TicketTier,
    ) -> None:
        ticket = ticket_factory(tier=tier_online_with_cancellation_enabled, status=Ticket.TicketStatus.CANCELLED)
        with pytest.raises(CancellationBlocked) as info:
            cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())
        assert info.value.reason == CancellationBlockReason.ALREADY_CANCELLED

    def test_free_ticket_cancels_no_stripe_call(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.FREE,
            price=Decimal("0"),
            allow_user_cancellation=True,
        )
        ticket = ticket_factory(tier=tier)
        tier.quantity_sold = 1
        tier.save(update_fields=["quantity_sold"])
        with patch("stripe.Refund.create") as mock_create:
            result = cancel_ticket_by_user(ticket, ticket.user, reason="moved", now=timezone.now())
        assert mock_create.call_count == 0
        assert result.refund_amount == Decimal("0")
        assert result.refund_status is None
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        assert ticket.cancelled_by_id == ticket.user_id
        assert ticket.cancellation_source == "user"
        assert ticket.cancellation_reason == "moved"
        tier.refresh_from_db()
        assert tier.quantity_sold == 0

    def test_paid_offline_ticket_records_kept_money(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
    ) -> None:
        """Regression #1010: a user cancelling a paid offline ticket gets no refund — the sale stays on record."""
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.OFFLINE,
            price=Decimal("20.00"),
            allow_user_cancellation=True,
        )
        ticket = ticket_factory(tier=tier)
        cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        assert ticket.offline_refund_amount == Decimal("0.00")

    def test_online_ticket_calls_stripe_with_idempotency_key(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        # Direct charges live on the connected account, so the refund must
        # target it via stripe_account.
        event.organization.stripe_account_id = "acct_connected_123"
        event.organization.save(update_fields=["stripe_account_id"])
        policy = {"tiers": [{"hours_before_event": 48, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_123")
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_abc"
            result = cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        assert kwargs["payment_intent"] == "pi_123"
        assert kwargs["amount"] == 4000
        assert kwargs["idempotency_key"] == f"refund:{payment.pk}:0:40.00"
        assert kwargs["metadata"]["ticket_id"] == str(ticket.id)
        assert kwargs["metadata"]["source"] == "user_cancellation"
        assert uuid.UUID(kwargs["metadata"]["refund_id"])  # parses; existence checked below
        assert kwargs["stripe_account"] == "acct_connected_123"
        assert result.refund_status == Payment.RefundStatus.PENDING
        payment.refresh_from_db()
        assert payment.stripe_refund_id == "re_abc"
        refund = Refund.objects.get(payment=payment)
        assert str(refund.pk) == kwargs["metadata"]["refund_id"]
        assert refund.status == Refund.RefundStatus.PENDING
        assert refund.amount == Decimal("40.00")
        assert refund.source == "user_cancellation"

    def test_failure_after_successful_refund_propagates_and_keeps_ticket(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        """If the DB step after Stripe fails, the error surfaces, the ticket stays ACTIVE and a warning is logged."""
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 48, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
            quantity_sold=1,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_boom")
        before = (payment.refund_amount, payment.stripe_refund_id)

        def _write_then_fail(locked_ticket: Ticket, *_: t.Any, **__: t.Any) -> None:
            Ticket.objects.filter(pk=locked_ticket.pk).update(status=Ticket.TicketStatus.CANCELLED)
            raise RuntimeError("db down")

        with (
            patch("stripe.Refund.create") as mock_create,
            patch("events.service.cancellation_service._finalize_cancellation", side_effect=_write_then_fail),
            patch("events.service.cancellation_service.logger") as log,
        ):
            mock_create.return_value.id = "re_boom"
            with pytest.raises(RuntimeError, match="db down"):
                cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())
        mock_create.assert_called_once()
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.ACTIVE
        # The whole transaction rolled back, including the Refund row and the Payment totals.
        assert Refund.objects.filter(payment=payment).count() == 0
        payment.refresh_from_db()
        assert (payment.refund_amount, payment.stripe_refund_id) == before
        assert any(c.args and c.args[0] == "cancel_rolled_back_after_refund" for c in log.warning.call_args_list)

    def test_online_ticket_omits_stripe_account_for_platform_account(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
        settings: t.Any,
    ) -> None:
        """When the org uses the platform's own Stripe account, omit ``stripe_account``."""
        settings.STRIPE_ACCOUNT = "acct_platform"
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        event.organization.stripe_account_id = "acct_platform"
        event.organization.save(update_fields=["stripe_account_id"])
        policy = {"tiers": [{"hours_before_event": 48, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_plat")
        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_plat"
            cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        assert "stripe_account" not in kwargs

    def test_partial_refund_before_cancel_caps_refund_at_remaining(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        """A prior organizer partial refund must not 400 the self-cancel — it caps it (#865)."""
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 0, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_partial")
        Refund.objects.create(
            payment=payment,
            amount=Decimal("10.00"),
            currency="EUR",
            status=Refund.RefundStatus.SUCCEEDED,
            source=Refund.Source.ORGANIZER_API,
        )

        with patch("stripe.Refund.create") as mock_create:
            mock_create.return_value.id = "re_capped"
            result = cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())

        mock_create.assert_called_once()
        assert mock_create.call_args.kwargs["amount"] == 3000  # 40 − 10 already refunded
        assert result.refund_amount == Decimal("30.00")
        assert result.refund_status == Payment.RefundStatus.PENDING
        row = Refund.objects.get(payment=payment, source=Refund.Source.USER_CANCELLATION)
        assert row.amount == Decimal("30.00")
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED

    def test_fully_refunded_ticket_cancels_with_zero_refund_and_no_stripe_call(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 0, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_covered")
        Refund.objects.create(
            payment=payment,
            amount=Decimal("40.00"),
            currency="EUR",
            status=Refund.RefundStatus.SUCCEEDED,
            source=Refund.Source.ORGANIZER_API,
        )

        with patch("stripe.Refund.create") as mock_create:
            result = cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())

        mock_create.assert_not_called()
        assert result.refund_amount == Decimal("0")
        assert result.refund_status is None
        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        assert Refund.objects.filter(payment=payment).count() == 1  # no new row

    def test_preview_shows_remaining_capped_refund(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 0, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_preview")
        Refund.objects.create(
            payment=payment,
            amount=Decimal("10.00"),
            currency="EUR",
            status=Refund.RefundStatus.PENDING,  # PENDING also counts against the remainder
            source=Refund.Source.ORGANIZER_API,
        )

        preview = build_cancellation_preview(ticket, timezone.now())

        assert preview.can_cancel is True
        assert preview.refund_amount == Decimal("30.00")
        # Policy windows stay gross-based — they display the policy tiers, not the remainder.
        assert preview.windows[0].refund_amount == Decimal("40.00")

    def test_stripe_failure_rolls_back_transaction(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        import stripe

        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 48, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        tier.quantity_sold = 1
        tier.save(update_fields=["quantity_sold"])
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_err")

        with patch("stripe.Refund.create", side_effect=stripe.error.APIError("boom")):
            with pytest.raises(StripeRefundFailed):
                cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())

        ticket.refresh_from_db()
        payment.refresh_from_db()
        tier.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.ACTIVE
        assert payment.refund_status is None
        assert tier.quantity_sold == 1
        assert Refund.objects.count() == 0

    def test_concurrent_refund_between_quote_and_lock_reports_actual_amount(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: t.Any,
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        """Regression for #870: the API/notification must report what Stripe actually
        refunded, not the pre-lock quote.

        Simulates a partial organizer refund landing between the pre-atomic
        ``quote_cancellation`` call and ``_refund_if_required``'s row lock: the quote
        is stale (computed before the partial refund existed), so
        ``cancel_ticket_by_user``'s internal ``quote_cancellation`` call is patched to
        return it, while the concurrent refund is already committed in the DB by the
        time the row lock re-checks the remaining balance.
        """
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        policy = {"tiers": [{"hours_before_event": 0, "refund_percentage": "100"}], "flat_fee": "0"}
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.ONLINE,
            price=Decimal("40.00"),
            allow_user_cancellation=True,
            refund_policy=policy,
        )
        ticket = ticket_factory(tier=tier, refund_policy_snapshot=policy)
        payment = payment_factory(ticket=ticket, amount=Decimal("40.00"), stripe_payment_intent_id="pi_race")

        stale_quote = quote_cancellation(ticket, timezone.now())
        assert stale_quote.refund_amount == Decimal("40.00")  # captured before the concurrent refund below

        # The "concurrent" organizer refund — already committed by the time the row
        # lock in `_refund_if_required` re-checks `remaining_refundable`.
        Refund.objects.create(
            payment=payment,
            amount=Decimal("15.00"),
            currency="EUR",
            status=Refund.RefundStatus.SUCCEEDED,
            source=Refund.Source.ORGANIZER_API,
        )

        with patch("events.service.cancellation_service.quote_cancellation", return_value=stale_quote):
            with patch("stripe.Refund.create") as mock_create:
                mock_create.return_value.id = "re_race_capped"
                result = cancel_ticket_by_user(ticket, ticket.user, reason="", now=timezone.now())

        mock_create.assert_called_once()
        # Called with the actual remainder (40 - 15), not the stale quoted 40.
        assert mock_create.call_args.kwargs["amount"] == 2500
        assert result.refund_amount == Decimal("25.00")
        assert result.ticket.status == Ticket.TicketStatus.CANCELLED
        # The TICKET_CANCELLED notification hint must match the actual issued amount.
        assert result.ticket._refund_amount == "25.00"  # type: ignore[attr-defined]
        assert result.ticket._refund_currency == "EUR"  # type: ignore[attr-defined]
        row = Refund.objects.get(payment=payment, source=Refund.Source.USER_CANCELLATION)
        assert row.amount == Decimal("25.00")
