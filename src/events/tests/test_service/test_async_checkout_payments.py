"""Async Checkout payments such as Pix (#1661).

Stripe sends ``checkout.session.completed`` with ``payment_status="unpaid"`` first. The money arrives
later in ``checkout.session.async_payment_succeeded``, or never, in ``checkout.session.async_payment_failed``.
These tests drive the real webhook entry point ``handle_event``.
"""

import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import RevelUser
from common.models import SiteSettings
from events.management.commands.provision_stripe_webhooks import CONNECT_EVENTS, PLATFORM_EVENTS
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    SeriesPass,
    StripeWebhookEvent,
    Ticket,
    TicketTier,
)
from events.service import stripe_service
from events.service.stripe_webhooks import handle_event
from events.tasks import cleanup_expired_payments

pytestmark = pytest.mark.django_db

_ACCOUNT = "acct_async_1661"
_NEW_EVENTS = ("checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed")


def _event(
    event_type: str,
    session_id: str,
    *,
    paid: bool,
    event_id: str,
    metadata: dict[str, str] | None = None,
    account: str | None = None,
) -> stripe.Event:
    """Build a Checkout session event; ``paid`` sets ``payment_status``."""
    session = {
        "object": "checkout.session",
        "id": session_id,
        "mode": "payment",
        "payment_status": "paid" if paid else "unpaid",
        "amount_total": 2500,
        "currency": "brl",
        "payment_intent": f"pi_{session_id}",
        "metadata": metadata or {},
        "success_url": f"{SiteSettings.get_solo().frontend_base_url}/events/x/y?payment_success=true",
    }
    payload: dict[str, t.Any] = {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "livemode": False,
        "data": {"object": session},
    }
    if account:
        payload["account"] = account
    return stripe.Event.construct_from(payload, "sk_test")


def _deliver(stripe_event: stripe.Event, capture: t.Any) -> list[t.MutableMapping[str, t.Any]]:
    """Run ``handle_event`` and its on-commit callbacks; return the captured log lines."""
    with capture_logs() as logs:
        with capture(execute=True):
            handle_event(stripe_event)
    return logs


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(event=event, name="Pix tier", price=Decimal("25.00"), currency="BRL")


@pytest.fixture
def pending_ticket(event: Event, tier: TicketTier, member_user: RevelUser) -> Ticket:
    """A PENDING ticket with a PENDING Payment for session ``cs_pix``."""
    ticket = Ticket.objects.create(
        event=event, tier=tier, user=member_user, guest_name="Pix Guest", status=Ticket.TicketStatus.PENDING
    )
    Payment.objects.create(
        ticket=ticket,
        user=member_user,
        stripe_session_id="cs_pix",
        amount=Decimal("25.00"),
        platform_fee=Decimal("1.25"),
        currency="BRL",
        status=Payment.PaymentStatus.PENDING,
        expires_at=timezone.now() + timedelta(minutes=15),
        raw_response={},
    )
    return ticket


@pytest.fixture
def stripe_refund() -> t.Iterator[MagicMock]:
    with patch("stripe.Refund.create") as mock_create:
        mock_create.return_value.id = "re_late"
        mock_create.return_value.status = "succeeded"
        yield mock_create


class TestTicketAsyncPayment:
    def test_unpaid_completion_then_async_success_confirms_the_ticket(
        self, pending_ticket: Ticket, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """The unpaid completion changes nothing. The async success settles the payment."""
        cap = django_capture_on_commit_callbacks
        completed = _event("checkout.session.completed", "cs_pix", paid=False, event_id="evt_1")
        _deliver(completed, cap)
        payment = Payment.objects.get(stripe_session_id="cs_pix")
        assert payment.status == Payment.PaymentStatus.PENDING
        pending_ticket.refresh_from_db()
        assert pending_ticket.status == Ticket.TicketStatus.PENDING

        succeeded = _event("checkout.session.async_payment_succeeded", "cs_pix", paid=True, event_id="evt_2")
        _deliver(succeeded, cap)

        payment.refresh_from_db()
        pending_ticket.refresh_from_db()
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert payment.stripe_payment_intent_id == "pi_cs_pix"
        assert pending_ticket.status == Ticket.TicketStatus.ACTIVE
        assert StripeWebhookEvent.objects.get(event_id="evt_2").outcome == StripeWebhookEvent.Outcome.HANDLED

    def test_redelivered_async_success_reenqueues_the_invoice(
        self, pending_ticket: Ticket, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """A redelivery of the same event id is not an error and retries the invoice task."""
        cap = django_capture_on_commit_callbacks
        succeeded = _event("checkout.session.async_payment_succeeded", "cs_pix", paid=True, event_id="evt_2")
        _deliver(succeeded, cap)

        with patch("events.tasks.generate_attendee_invoice_task.delay") as delay_spy:
            _deliver(succeeded, cap)

        delay_spy.assert_called_once_with("cs_pix")
        assert Payment.objects.get(stripe_session_id="cs_pix").status == Payment.PaymentStatus.SUCCEEDED
        pending_ticket.refresh_from_db()
        assert pending_ticket.status == Ticket.TicketStatus.ACTIVE

    def test_async_failure_is_logged_and_changes_no_rows(
        self, pending_ticket: Ticket, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """A failed async payment is recorded as handled. The sweep frees the places later."""
        cap = django_capture_on_commit_callbacks
        _deliver(_event("checkout.session.completed", "cs_pix", paid=False, event_id="evt_1"), cap)

        failed = _event("checkout.session.async_payment_failed", "cs_pix", paid=False, event_id="evt_3")
        logs = _deliver(failed, cap)

        assert Payment.objects.get(stripe_session_id="cs_pix").status == Payment.PaymentStatus.PENDING
        pending_ticket.refresh_from_db()
        assert pending_ticket.status == Ticket.TicketStatus.PENDING
        assert StripeWebhookEvent.objects.get(event_id="evt_3").outcome == StripeWebhookEvent.Outcome.HANDLED
        (line,) = [log for log in logs if log["event"] == "stripe_session_async_payment_failed"]
        assert line["session_id"] == "cs_pix"


class TestLateSuccessAfterSweep:
    def test_async_success_after_the_sweep_refunds_the_orphan(
        self,
        organization: Organization,
        event: Event,
        pending_ticket: Ticket,
        stripe_refund: MagicMock,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        """The sweep deletes an expired PENDING payment. A later async success is refunded in full."""
        organization.stripe_account_id = _ACCOUNT
        organization.save(update_fields=["stripe_account_id"])
        Payment.objects.filter(stripe_session_id="cs_pix").update(expires_at=timezone.now() - timedelta(minutes=1))
        cleanup_expired_payments()
        assert not Payment.objects.filter(stripe_session_id="cs_pix").exists()
        assert not Ticket.objects.filter(pk=pending_ticket.pk).exists()

        metadata = {
            "ticket_ids": str(uuid.uuid4()),
            "event_id": str(event.id),
            "user_id": str(uuid.uuid4()),
            "batch_size": "1",
        }
        late = _event(
            "checkout.session.async_payment_succeeded",
            "cs_pix",
            paid=True,
            event_id="evt_late",
            metadata=metadata,
            account=_ACCOUNT,
        )
        _deliver(late, django_capture_on_commit_callbacks)

        stripe_refund.assert_called_once()
        assert stripe_refund.call_args.kwargs["payment_intent"] == "pi_cs_pix"
        assert stripe_refund.call_args.kwargs["stripe_account"] == _ACCOUNT


class TestSeriesPassAsyncPayment:
    def test_async_success_activates_the_pass_and_its_tickets(
        self,
        organization: Organization,
        event: Event,
        tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        """A pass bought with Pix stays PENDING after the unpaid completion and turns ACTIVE on async success."""
        series = EventSeries.objects.create(organization=organization, name="S", slug="s-1661")
        series_pass = SeriesPass.objects.create(
            event_series=series, name="Pass", price=Decimal("25.00"), pro_rata_discount=Decimal("0"), currency="BRL"
        )
        held_pass = HeldSeriesPass.objects.create(
            series_pass=series_pass,
            user=member_user,
            price_paid=Decimal("25.00"),
            stripe_session_id="cs_pass_pix",
        )
        ticket = Ticket.objects.create(
            event=event,
            tier=tier,
            user=member_user,
            guest_name="Pass Guest",
            held_pass=held_pass,
            status=Ticket.TicketStatus.PENDING,
        )
        payment = Payment.objects.create(
            ticket=ticket,
            user=member_user,
            stripe_session_id="cs_pass_pix",
            amount=Decimal("25.00"),
            platform_fee=Decimal("0.00"),
            currency="BRL",
            status=Payment.PaymentStatus.PENDING,
            raw_response={},
        )
        cap = django_capture_on_commit_callbacks
        _deliver(_event("checkout.session.completed", "cs_pass_pix", paid=False, event_id="evt_p1"), cap)
        held_pass.refresh_from_db()
        assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING

        _deliver(_event("checkout.session.async_payment_succeeded", "cs_pass_pix", paid=True, event_id="evt_p2"), cap)

        held_pass.refresh_from_db()
        payment.refresh_from_db()
        ticket.refresh_from_db()
        assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert ticket.status == Ticket.TicketStatus.ACTIVE


@pytest.mark.parametrize("event_type", _NEW_EVENTS)
def test_webhook_endpoints_subscribe_to_the_async_events(event_type: str) -> None:
    """Both provisioned endpoints (platform and Connect) receive the async payment events."""
    assert event_type in PLATFORM_EVENTS
    assert event_type in CONNECT_EVENTS


@pytest.mark.parametrize("currency", ["EUR", "BRL"])
class TestSessionCreateParams:
    """Every Checkout session sets the Pix expiry and never pins ``payment_method_types``."""

    def _assert_params(self, create: MagicMock) -> None:
        create.assert_called_once()
        kwargs = create.call_args.kwargs
        assert kwargs["payment_method_options"] == {"pix": {"expires_after_seconds": 900}}
        assert "payment_method_types" not in kwargs

    def test_ticket_session(
        self, event: Event, tier: TicketTier, pending_ticket: Ticket, member_user: RevelUser, currency: str
    ) -> None:
        with patch("events.service.stripe_service.Session.create") as create:
            stripe_service._create_stripe_session(  # noqa: SLF001
                event=event,
                tier=tier,
                user=member_user,
                tickets=[pending_ticket],
                line_items=[
                    {
                        "price_data": {
                            "currency": currency.lower(),
                            "product_data": {"name": "T"},
                            "unit_amount": 2500,
                        },
                        "quantity": 1,
                    }
                ],
                application_fee_amount=125,
                expires_at=timezone.now() + timedelta(minutes=30),
                site=SiteSettings.get_solo(),
            )
        self._assert_params(create)

    def test_series_pass_session(
        self, organization: Organization, pending_ticket: Ticket, member_user: RevelUser, currency: str
    ) -> None:
        series = EventSeries.objects.create(organization=organization, name="S", slug="s-1661-b")
        series_pass = SeriesPass.objects.create(
            event_series=series,
            name="Pass",
            price=Decimal("25.00"),
            pro_rata_discount=Decimal("0"),
            currency=currency,
        )
        held_pass = HeldSeriesPass.objects.create(
            series_pass=series_pass, user=member_user, price_paid=Decimal("25.00")
        )
        with patch("events.service.stripe_service.Session.create") as create:
            stripe_service._create_series_pass_stripe_session(  # noqa: SLF001
                held_pass=held_pass,
                org=organization,
                user=member_user,
                tickets=[pending_ticket],
                total=Decimal("25.00"),
                application_fee_amount=125,
                expires_at=timezone.now() + timedelta(minutes=30),
                site=SiteSettings.get_solo(),
            )
        self._assert_params(create)
