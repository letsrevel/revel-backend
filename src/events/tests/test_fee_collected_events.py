"""``platform.fee_collected`` is emitted once per checkout session and once per paid membership invoice (#1681)."""

import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from django.db import connection

from events.models import (
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    Organization,
    Payment,
    Ticket,
    TicketTier,
)
from events.service.stripe_webhooks import StripeEventHandler
from events.service.subscription.stripe import sync as subscription_stripe_sync
from events.tests.test_series_pass.test_backfill import _completed_checkout_event
from events.tests.test_service.test_subscription_platform_fee import (  # noqa: F401  (fixtures)
    online_plan,
    site_settings,
    stripe_org,
    subscriber,
)
from webhooks.catalog import render
from webhooks.models import Destination, OutboundEvent

pytestmark = pytest.mark.django_db

_RETRIEVE = "events.service.subscription.stripe.payloads.stripe.Invoice.retrieve"
_EMIT = "webhooks.service.operator_events.emit"


@pytest.fixture(autouse=True)
def _no_fan_out() -> t.Iterator[None]:
    with mock.patch("webhooks.tasks.fan_out.delay"):
        yield


def _fee_events() -> list[OutboundEvent]:
    return list(OutboundEvent.objects.filter(type="platform.fee_collected"))


def _complete(session_id: str, account: str | None = "acct_connected_fee") -> None:
    """Complete *session_id*. A connected-account session carries ``account``; a platform session does not."""
    event = _completed_checkout_event(session_id)
    event.account = account
    StripeEventHandler(event).handle_checkout_session_completed(event)


@pytest.fixture
def pending_payments(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
) -> t.Callable[..., list[Payment]]:
    """Build PENDING payments that share one session: one ``(currency, fee)`` pair for each payment."""

    def _make(session_id: str, fees: list[tuple[str, str]], **ticket_kwargs: t.Any) -> list[Payment]:
        tier = tier_factory()
        return [
            payment_factory(
                ticket_factory(tier=tier, **ticket_kwargs),
                status=Payment.PaymentStatus.PENDING,
                stripe_session_id=session_id,
                stripe_payment_intent_id=None,
                currency=currency,
                platform_fee=Decimal(fee),
            )
            for currency, fee in fees
        ]

    return _make


class TestCheckoutFee:
    def test_one_event_sums_the_fee_for_each_currency(self, pending_payments: t.Callable[..., list[Payment]]) -> None:
        payments = pending_payments("cs_fee_1", [("EUR", "1.20"), ("EUR", "0.30"), ("USD", "2.00")])

        _complete("cs_fee_1")

        (event,) = _fee_events()
        assert event.dedup_key == "fee:session:cs_fee_1"
        assert event.payload["organization_id"] == str(payments[0].ticket.event.organization_id)
        assert event.payload["source"] == "checkout"
        assert event.payload["reference"] == "cs_fee_1"
        assert {a["currency"]: Decimal(str(a["amount"])) for a in event.payload["amounts"]} == {
            "EUR": Decimal("1.50"),
            "USD": Decimal("2.00"),
        }

    def test_zero_fee_emits_nothing(self, pending_payments: t.Callable[..., list[Payment]]) -> None:
        pending_payments("cs_fee_0", [("EUR", "0.00")])

        _complete("cs_fee_0")

        assert _fee_events() == []

    def test_a_platform_account_session_emits_nothing(self, pending_payments: t.Callable[..., list[Payment]]) -> None:
        """A session on the platform's own account (no ``account`` on the event) carried no application fee."""
        pending_payments("cs_fee_platform", [("EUR", "1.00")])

        _complete("cs_fee_platform", account=None)

        assert _fee_events() == []

    def test_the_session_account_decides_not_the_current_binding(
        self, pending_payments: t.Callable[..., list[Payment]], settings: t.Any
    ) -> None:
        """Bound to the platform after the connected session was built: the fee was still collected."""
        settings.STRIPE_ACCOUNT = "acct_platform_test"
        (payment,) = pending_payments("cs_fee_rebound", [("EUR", "1.00")])
        Organization.objects.filter(pk=payment.ticket.event.organization_id).update(
            stripe_account_id="acct_platform_test"
        )

        _complete("cs_fee_rebound")

        assert len(_fee_events()) == 1

    def test_a_platform_session_of_a_now_connected_organization_emits_nothing(
        self, pending_payments: t.Callable[..., list[Payment]]
    ) -> None:
        """Connected after the platform session was built: that session still carried no fee."""
        (payment,) = pending_payments("cs_fee_unbound", [("EUR", "1.00")])
        Organization.objects.filter(pk=payment.ticket.event.organization_id).update(stripe_account_id="acct_new")

        _complete("cs_fee_unbound", account=None)

        assert _fee_events() == []

    def test_a_replayed_webhook_emits_once(self, pending_payments: t.Callable[..., list[Payment]]) -> None:
        pending_payments("cs_fee_2", [("EUR", "1.00")])

        _complete("cs_fee_2")
        _complete("cs_fee_2")

        assert len(_fee_events()) == 1

    def test_only_payments_moved_by_this_call_count(self, pending_payments: t.Callable[..., list[Payment]]) -> None:
        paid, _ = pending_payments("cs_fee_3", [("EUR", "5.00"), ("EUR", "1.00")])
        Payment.objects.filter(pk=paid.pk).update(status=Payment.PaymentStatus.SUCCEEDED)

        _complete("cs_fee_3")

        (event,) = _fee_events()
        assert [Decimal(str(a["amount"])) for a in event.payload["amounts"]] == [Decimal("1.00")]

    def test_a_late_payment_on_a_cancelled_ticket_still_counts_the_fee(
        self, pending_payments: t.Callable[..., list[Payment]]
    ) -> None:
        pending_payments("cs_fee_4", [("EUR", "1.00")], status=Ticket.TicketStatus.CANCELLED)

        with mock.patch("events.tasks.refunds.refund_late_payment.delay"):
            _complete("cs_fee_4")

        (event,) = _fee_events()
        assert event.dedup_key == "fee:session:cs_fee_4"
        assert [Decimal(str(a["amount"])) for a in event.payload["amounts"]] == [Decimal("1.00")]

    def test_a_failed_emit_does_not_roll_back_the_payment(
        self, pending_payments: t.Callable[..., list[Payment]]
    ) -> None:
        """A database error in the notification: the savepoint keeps the payment write, and Stripe does not retry."""
        payments = pending_payments("cs_fee_boom", [("EUR", "1.00")])

        def failing_emit(*args: t.Any, **kwargs: t.Any) -> None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")  # aborts the transaction unless a savepoint wraps it

        with mock.patch(_EMIT, side_effect=failing_emit):
            _complete("cs_fee_boom")

        assert {p.status for p in Payment.objects.filter(pk__in=[p.pk for p in payments])} == {
            Payment.PaymentStatus.SUCCEEDED
        }
        assert _fee_events() == []

    def test_a_payload_error_does_not_roll_back_the_payment(
        self, pending_payments: t.Callable[..., list[Payment]]
    ) -> None:
        (payment,) = pending_payments("cs_fee_bad", [("EUR", "1.00")])

        with mock.patch("webhooks.catalog_operator.FeeAmount", side_effect=ValueError("bad")):
            _complete("cs_fee_bad")

        payment.refresh_from_db()
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert _fee_events() == []

    @pytest.mark.parametrize("provider", [Destination.Provider.DISCORD, Destination.Provider.PUSHOVER])
    def test_the_event_renders_from_real_payment_rows(
        self, pending_payments: t.Callable[..., list[Payment]], provider: str
    ) -> None:
        payments = pending_payments("cs_fee_render", [("EUR", "1.20"), ("EUR", "0.30")])
        organization = payments[0].ticket.event.organization

        _complete("cs_fee_render")

        (event,) = _fee_events()
        destination = Destination(scope=Destination.Scope.OPERATOR, provider=provider, name="d", event_types=[])
        item = render(event, destination)
        assert item.title == "Fee collected"
        assert "1.50 EUR" in item.description
        assert organization.name in item.description


@pytest.mark.usefixtures("site_settings")
class TestMembershipFee:
    @pytest.fixture
    def subscription(self, request: pytest.FixtureRequest) -> MembershipSubscription:
        plan: MembershipSubscriptionPlan = request.getfixturevalue("online_plan")
        return MembershipSubscription.objects.create(
            user=request.getfixturevalue("subscriber"),
            plan=plan,
            organization=plan.tier.organization,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_subscription_id="sub_fee",
        )

    @staticmethod
    def _invoice(invoice_id: str, **extra: object) -> dict[str, object]:
        return {
            "id": invoice_id,
            "parent": {"subscription_details": {"subscription": "sub_fee"}},
            "amount_paid": 1000,
            "currency": "eur",
            "lines": {"data": [{"period": {"start": 1_800_000_000, "end": 1_800_000_000 + 30 * 86400}}]},
            **extra,
        }

    @staticmethod
    def _retrieved(fee_minor: int | None) -> dict[str, object]:
        return {
            "payments": {
                "data": [
                    {
                        "payment": {
                            "type": "payment_intent",
                            "payment_intent": {"id": "pi_x", "application_fee_amount": fee_minor},
                        }
                    }
                ]
            }
        }

    def _record(self, invoice_id: str, *, fee_minor: int | None = 180, succeeded: bool = True) -> None:
        with mock.patch(_RETRIEVE, return_value=self._retrieved(fee_minor)):
            subscription_stripe_sync.record_stripe_payment_from_invoice(self._invoice(invoice_id), succeeded=succeeded)

    def test_a_failed_emit_does_not_roll_back_the_payment(self, subscription: MembershipSubscription) -> None:
        with mock.patch(_EMIT, side_effect=RuntimeError("boom")):
            self._record("in_fee_boom")

        payment = MembershipPayment.objects.get(stripe_invoice_id="in_fee_boom")
        assert payment.status == MembershipPayment.PaymentStatus.SUCCEEDED
        assert _fee_events() == []

    def test_a_paid_invoice_emits_one_event_even_when_redelivered(self, subscription: MembershipSubscription) -> None:
        self._record("in_fee_a")
        self._record("in_fee_a")

        (event,) = _fee_events()
        assert event.dedup_key == "fee:invoice:in_fee_a"
        assert event.payload["organization_id"] == str(subscription.organization_id)
        assert event.payload["source"] == "membership"
        assert [(a["currency"], Decimal(str(a["amount"]))) for a in event.payload["amounts"]] == [
            ("EUR", Decimal("1.80"))
        ]

    def test_a_row_that_pre_existed_as_failed_still_emits(self, subscription: MembershipSubscription) -> None:
        self._record("in_fee_b", succeeded=False)
        assert _fee_events() == []

        self._record("in_fee_b")

        assert [e.dedup_key for e in _fee_events()] == ["fee:invoice:in_fee_b"]

    def test_a_zero_fee_emits_nothing(self, subscription: MembershipSubscription) -> None:
        self._record("in_fee_c", fee_minor=None)

        assert _fee_events() == []

    def test_a_failed_invoice_emits_nothing(self, subscription: MembershipSubscription) -> None:
        self._record("in_fee_d", succeeded=False)

        assert _fee_events() == []
