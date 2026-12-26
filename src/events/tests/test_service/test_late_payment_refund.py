"""A payment that completes after its ticket was cancelled is refunded, not confirmed (#1459)."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.utils import timezone

from events.exceptions import NothingToRefundError
from events.models import Event, Payment, Refund, Ticket, TicketTier
from events.service.stripe_webhooks import StripeEventHandler
from events.tasks.payments import requeue_late_payment_refunds
from events.tasks.refunds import (
    _record_late_payment_failure,
    refund_late_payment,
    refund_one_cancelled_event_ticket,
)
from events.tests.test_series_pass.test_backfill import _completed_checkout_event
from notifications.enums import NotificationType

pytestmark = pytest.mark.django_db

_SESSION = "cs_late_1459"


@pytest.fixture
def stripe_refund() -> t.Iterator[MagicMock]:
    with patch("stripe.Refund.create") as mock_create:
        mock_create.return_value.id = "re_late"
        yield mock_create


@pytest.fixture
def cancelled_ticket_payment(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
) -> Payment:
    """A PENDING online payment whose ticket was cancelled before the checkout completed."""
    ticket = ticket_factory(tier=tier_factory(), status=Ticket.TicketStatus.CANCELLED)
    return payment_factory(
        ticket, status=Payment.PaymentStatus.PENDING, stripe_session_id=_SESSION, stripe_payment_intent_id=None
    )


def _mark_due(payment: Payment, *, minutes_ago: int = 0) -> None:
    Payment.objects.filter(pk=payment.pk).update(
        status=Payment.PaymentStatus.SUCCEEDED,
        refund_status=Payment.RefundStatus.PENDING,
        stripe_payment_intent_id=f"pi_{payment.pk}",
        updated_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


class TestWebhookMarksTheLatePayment:
    def test_the_payment_gets_the_refund_due_marker_and_no_confirmation(
        self, cancelled_ticket_payment: Payment, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        event = _completed_checkout_event(_SESSION)
        with (
            patch("events.tasks.refunds.refund_late_payment.delay") as dispatch,
            patch("notifications.signals.payment._send_payment_confirmation") as confirmation,
        ):
            with django_capture_on_commit_callbacks(execute=True):
                StripeEventHandler(event).handle_checkout_session_completed(event)

        payment = Payment.objects.get(pk=cancelled_ticket_payment.pk)
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert payment.refund_status == Payment.RefundStatus.PENDING
        assert payment.stripe_payment_intent_id == f"pi_{_SESSION}"
        assert Ticket.objects.get(pk=payment.ticket_id).status == Ticket.TicketStatus.CANCELLED
        dispatch.assert_called_once_with(str(payment.pk))
        confirmation.assert_not_called()

    def test_a_zero_amount_row_is_recorded_without_a_refund(
        self, cancelled_ticket_payment: Payment, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        Payment.objects.filter(pk=cancelled_ticket_payment.pk).update(amount=0)
        event = _completed_checkout_event(_SESSION)
        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            with django_capture_on_commit_callbacks(execute=True):
                StripeEventHandler(event).handle_checkout_session_completed(event)

        payment = Payment.objects.get(pk=cancelled_ticket_payment.pk)
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert payment.refund_status is None
        dispatch.assert_not_called()

    def test_a_replayed_event_does_not_undo_a_refund(
        self, cancelled_ticket_payment: Payment, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        Payment.objects.filter(pk=cancelled_ticket_payment.pk).update(
            status=Payment.PaymentStatus.REFUNDED, refund_status=Payment.RefundStatus.SUCCEEDED
        )
        event = _completed_checkout_event(_SESSION)
        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            with django_capture_on_commit_callbacks(execute=True):
                StripeEventHandler(event).handle_checkout_session_completed(event)

        payment = Payment.objects.get(pk=cancelled_ticket_payment.pk)
        assert payment.status == Payment.PaymentStatus.REFUNDED
        assert payment.refund_status == Payment.RefundStatus.SUCCEEDED
        dispatch.assert_not_called()


class TestRefundLatePaymentTask:
    def test_refunds_the_full_amount_as_a_late_payment(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)

        refund_late_payment(str(cancelled_ticket_payment.pk))

        refund = Refund.objects.get(payment=cancelled_ticket_payment)
        assert refund.source == Refund.Source.LATE_PAYMENT
        assert refund.status == Refund.RefundStatus.PENDING
        assert refund.amount == cancelled_ticket_payment.amount
        assert stripe_refund.call_args.kwargs["payment_intent"] == f"pi_{cancelled_ticket_payment.pk}"

    def test_a_second_run_refunds_nothing_more(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)

        refund_late_payment(str(cancelled_ticket_payment.pk))
        refund_late_payment(str(cancelled_ticket_payment.pk))

        assert stripe_refund.call_count == 1
        assert Refund.objects.filter(payment=cancelled_ticket_payment).count() == 1

    def test_a_partial_refund_in_flight_stops_the_task(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        Refund.objects.create(
            payment=cancelled_ticket_payment,
            amount=cancelled_ticket_payment.amount / 2,
            currency=cancelled_ticket_payment.currency,
            status=Refund.RefundStatus.PENDING,
            source=Refund.Source.ORGANIZER_API,
        )

        refund_late_payment(str(cancelled_ticket_payment.pk))

        stripe_refund.assert_not_called()
        assert Refund.objects.filter(payment=cancelled_ticket_payment).count() == 1

    def test_nothing_to_refund_clears_the_marker(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        Payment.objects.filter(pk=cancelled_ticket_payment.pk).update(amount=0)

        refund_late_payment(str(cancelled_ticket_payment.pk))

        stripe_refund.assert_not_called()
        assert Payment.objects.get(pk=cancelled_ticket_payment.pk).refund_status is None

    def test_a_ticket_that_is_not_cancelled_is_not_refunded(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        Ticket.objects.filter(pk=cancelled_ticket_payment.ticket_id).update(status=Ticket.TicketStatus.ACTIVE)

        refund_late_payment(str(cancelled_ticket_payment.pk))

        stripe_refund.assert_not_called()
        assert Payment.objects.get(pk=cancelled_ticket_payment.pk).refund_status is None  # marker ended

    def test_a_transient_stripe_error_keeps_the_marker_for_a_retry(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        stripe_refund.side_effect = stripe.error.APIConnectionError("network blip")

        refund_late_payment(str(cancelled_ticket_payment.pk))

        assert not Refund.objects.filter(payment=cancelled_ticket_payment).exists()
        assert Payment.objects.get(pk=cancelled_ticket_payment.pk).refund_status == Payment.RefundStatus.PENDING

    def test_a_transient_error_past_the_retry_window_is_recorded_as_failed(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=7 * 60)
        stripe_refund.side_effect = stripe.error.APIConnectionError("still down")

        with patch("events.tasks.refunds.logger") as log:
            refund_late_payment(str(cancelled_ticket_payment.pk))

        assert Payment.objects.get(pk=cancelled_ticket_payment.pk).refund_status == Payment.RefundStatus.FAILED
        assert log.error.call_args.args[0] == "late_payment_refund_failed"

    def test_a_stripe_failure_is_recorded_as_failed(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        stripe_refund.side_effect = stripe.StripeError("card network down")

        with patch("events.tasks.refunds.logger") as log:
            refund_late_payment(str(cancelled_ticket_payment.pk))

        refund = Refund.objects.get(payment=cancelled_ticket_payment)
        assert refund.status == Refund.RefundStatus.FAILED
        assert refund.source == Refund.Source.LATE_PAYMENT
        payment = Payment.objects.get(pk=cancelled_ticket_payment.pk)
        assert payment.refund_status == Payment.RefundStatus.FAILED
        assert log.error.call_args.args[0] == "late_payment_refund_failed"

    def test_a_retry_after_a_lost_response_sends_the_same_stripe_request(
        self, cancelled_ticket_payment: Payment, stripe_refund: MagicMock
    ) -> None:
        """Stripe rejects a reused idempotency key whose parameters differ, so the metadata must match too."""
        _mark_due(cancelled_ticket_payment)
        stripe_refund.side_effect = stripe.error.APIConnectionError("response lost")

        refund_late_payment(str(cancelled_ticket_payment.pk))
        refund_late_payment(str(cancelled_ticket_payment.pk))

        first, second = (call.kwargs for call in stripe_refund.call_args_list)
        assert first == second

    def test_a_failure_does_not_overwrite_a_refund_that_another_attempt_made(
        self, cancelled_ticket_payment: Payment
    ) -> None:
        _mark_due(cancelled_ticket_payment)
        Refund.objects.create(
            payment=cancelled_ticket_payment,
            amount=cancelled_ticket_payment.amount,
            currency=cancelled_ticket_payment.currency,
            status=Refund.RefundStatus.PENDING,
            source=Refund.Source.LATE_PAYMENT,
        )

        _record_late_payment_failure(str(cancelled_ticket_payment.pk), "stale failure", "StripeRefundFailed")

        assert not Refund.objects.filter(payment=cancelled_ticket_payment, status=Refund.RefundStatus.FAILED).exists()
        assert Payment.objects.get(pk=cancelled_ticket_payment.pk).refund_status == Payment.RefundStatus.PENDING


class TestSweepRequeuesLostDispatches:
    def test_an_old_due_payment_is_requeued(self, cancelled_ticket_payment: Payment) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=11)

        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            assert requeue_late_payment_refunds() == 1

        dispatch.assert_called_once_with(str(cancelled_ticket_payment.pk))

    def test_a_fresh_due_payment_waits_for_its_own_dispatch(self, cancelled_ticket_payment: Payment) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=2)

        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            assert requeue_late_payment_refunds() == 0

        dispatch.assert_not_called()

    def test_a_refund_in_flight_is_not_requeued(self, cancelled_ticket_payment: Payment) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=11)
        Refund.objects.create(
            payment=cancelled_ticket_payment,
            amount=cancelled_ticket_payment.amount,
            currency=cancelled_ticket_payment.currency,
            status=Refund.RefundStatus.PENDING,
            source=Refund.Source.USER_CANCELLATION,
        )

        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            assert requeue_late_payment_refunds() == 0

        dispatch.assert_not_called()


class TestSweepFilters:
    def test_a_payment_on_an_active_ticket_is_not_requeued(self, cancelled_ticket_payment: Payment) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=11)
        Ticket.objects.filter(pk=cancelled_ticket_payment.ticket_id).update(status=Ticket.TicketStatus.ACTIVE)

        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            assert requeue_late_payment_refunds() == 0

        dispatch.assert_not_called()

    def test_a_failed_late_refund_is_not_requeued(self, cancelled_ticket_payment: Payment) -> None:
        _mark_due(cancelled_ticket_payment, minutes_ago=11)
        Payment.objects.filter(pk=cancelled_ticket_payment.pk).update(refund_status=Payment.RefundStatus.FAILED)
        Refund.objects.create(
            payment=cancelled_ticket_payment,
            amount=cancelled_ticket_payment.amount,
            currency=cancelled_ticket_payment.currency,
            status=Refund.RefundStatus.FAILED,
            source=Refund.Source.LATE_PAYMENT,
        )

        with patch("events.tasks.refunds.refund_late_payment.delay") as dispatch:
            assert requeue_late_payment_refunds() == 0

        dispatch.assert_not_called()


def test_the_event_cancel_sweep_refunds_a_checkout_that_completed_between_its_steps(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    ticket = ticket_factory(tier=tier_factory(), status=Ticket.TicketStatus.ACTIVE)
    payment = payment_factory(ticket)  # SUCCEEDED with an intent: confirmed after the refund step looked
    Event.objects.filter(pk=ticket.event_id).update(status=Event.EventStatus.CANCELLED)

    with (
        patch("events.service.refund_service.issue_refund", side_effect=NothingToRefundError("still pending")),
        patch("events.tasks.refunds.refund_late_payment.delay") as dispatch,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            refund_one_cancelled_event_ticket(str(ticket.pk))

    assert Ticket.objects.get(pk=ticket.pk).status == Ticket.TicketStatus.CANCELLED
    assert Payment.objects.get(pk=payment.pk).refund_status == Payment.RefundStatus.PENDING
    dispatch.assert_called_once_with(str(payment.pk))


def test_no_payment_confirmation_for_a_cancelled_ticket(
    cancelled_ticket_payment: Payment, django_capture_on_commit_callbacks: t.Any
) -> None:
    with patch("notifications.signals.payment.notification_requested") as requested:
        with django_capture_on_commit_callbacks(execute=True):
            cancelled_ticket_payment.status = Payment.PaymentStatus.SUCCEEDED
            cancelled_ticket_payment.save(update_fields=["status"])

    sent = [call.kwargs.get("notification_type") for call in requested.send.call_args_list]
    assert NotificationType.PAYMENT_CONFIRMATION not in sent


def test_a_failed_refund_dispatch_does_not_stop_the_event_cancel_callbacks(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    ticket = ticket_factory(tier=tier_factory(), status=Ticket.TicketStatus.ACTIVE)
    payment_factory(ticket)
    Event.objects.filter(pk=ticket.event_id).update(status=Event.EventStatus.CANCELLED)

    with (
        patch("events.service.refund_service.issue_refund", side_effect=NothingToRefundError("still pending")),
        patch("events.tasks.refunds.refund_late_payment.delay", side_effect=RuntimeError("broker down")),
        patch("events.tasks.attendees.build_attendee_visibility_flags.delay") as visibility,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            refund_one_cancelled_event_ticket(str(ticket.pk))

    visibility.assert_called_once_with(str(ticket.event_id))
