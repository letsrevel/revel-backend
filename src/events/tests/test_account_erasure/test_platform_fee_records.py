"""The platform fees of payments that an account deletion removes stay on the monthly fee invoice.

The deletion copies each fee-bearing payment that it removes into a ``PlatformFeeRecord`` without a name,
an email address or a user id, and the invoice run counts those records like live payments.

Tests that delete through the API, and the threaded test, need ``transaction=True``: without a real commit
the deletion task never runs, and a second connection sees no rows or lock waits.
"""

import ast
import hashlib
import hmac
import json
import threading
import time
import typing as t
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.db import connection, transaction
from django.db.models import CASCADE, Model
from django.test.client import Client
from django.utils import timezone

from accounts.models import RevelUser
from accounts.service import gdpr
from accounts.tasks.gdpr import delete_user_account
from common.models import SiteSettings
from conftest import RevelUserFactory
from events.models import (
    Event,
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    Payment,
    PlatformFeeInvoice,
    PlatformFeeRecord,
    Ticket,
)
from events.service.invoice_service import generate_invoices_for_period, render_invoice_pdf
from events.service.member_register_linking import link_record
from events.service.platform_fee_record_service import record_fees_of_removed_payments
from events.tests.test_account_erasure.conftest import delete_through_api, make_payment, make_ticket
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Runner

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]

_PAID_AT = timezone.make_aware(datetime(2026, 5, 14, 12, 0))
_PERIOD = (date(2026, 5, 1), date(2026, 5, 31))
_UPCOMING = -timedelta(days=5)
_SECRET = "whsec_fee_records"
_ACCOUNT = "acct_fee_records"


@pytest.fixture(autouse=True)
def outside_services(settings: t.Any, tmp_path: Path) -> t.Iterator[None]:
    """Fake PDF rendering and Stripe; keep the files of the test in its own folder."""
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STRIPE_WEBHOOK_SECRETS = [_SECRET]
    with (
        patch("common.service.invoice_utils.HTML") as html,
        patch("stripe.Subscription.cancel"),
        patch("stripe.checkout.Session.expire"),
    ):
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield


@pytest.fixture(autouse=True)
def site_settings() -> SiteSettings:
    """The platform details that an invoice snapshots; the platform is in Italy at 22% VAT."""
    site = SiteSettings.get_solo()
    site.platform_business_name = "Revel Platform"
    site.platform_business_address = "Via Roma 1, Roma"
    site.platform_vat_id = "IT12345678901"
    site.platform_vat_country = "IT"
    site.platform_vat_rate = Decimal("22.00")
    site.save()
    return site


def _fees(amount: str, fee: str, net: str, vat: str, rate: str = "22.00") -> dict[str, t.Any]:
    return {
        "amount": Decimal(amount),
        "platform_fee": Decimal(fee),
        "platform_fee_net": Decimal(net),
        "platform_fee_vat": Decimal(vat),
        "platform_fee_vat_rate": Decimal(rate),
    }


def _ticket_payment(
    user: RevelUser,
    event: Event,
    values: dict[str, t.Any],
    *,
    ticket_status: str = Ticket.TicketStatus.CANCELLED,
    status: str = Payment.PaymentStatus.SUCCEEDED,
) -> Payment:
    """A ticket payment in the billed month. A CANCELLED ticket is never kept by the deletion."""
    payment = make_payment(make_ticket(user, event, status=ticket_status), status=status)
    Payment.objects.filter(pk=payment.pk).update(created_at=_PAID_AT, **values)
    payment.refresh_from_db()
    return payment


def _subscription(
    user: RevelUser | None,
    organization: Organization,
    status: str = MembershipSubscription.SubscriptionStatus.CANCELLED,
    **kwargs: t.Any,
) -> MembershipSubscription:
    tier = MembershipTier.objects.create(organization=organization, name=f"Fee tier {MembershipTier.objects.count()}")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    return MembershipSubscription.objects.create(
        user=user, plan=plan, organization=organization, status=status, **kwargs
    )


def _membership_payment(
    subscription: MembershipSubscription,
    values: dict[str, t.Any],
    *,
    status: str = MembershipPayment.PaymentStatus.SUCCEEDED,
    **kwargs: t.Any,
) -> MembershipPayment:
    payment = MembershipPayment.objects.create(
        subscription=subscription,
        currency="EUR",
        status=status,
        period_start=_PAID_AT,
        period_end=_PAID_AT + timedelta(days=30),
        **values,
        **kwargs,
    )
    MembershipPayment.objects.filter(pk=payment.pk).update(created_at=_PAID_AT)
    payment.refresh_from_db()
    return payment


def _record(
    organization: Organization | None,
    values: dict[str, t.Any],
    *,
    source: str = PlatformFeeRecord.Source.TICKET,
    **kwargs: t.Any,
) -> PlatformFeeRecord:
    """A record as the writer leaves it, for tests of the invoice run alone."""
    fields: dict[str, t.Any] = {"currency": "EUR", "status": PlatformFeeRecord.Status.SUCCEEDED, **values, **kwargs}
    return PlatformFeeRecord.objects.create(organization=organization, source=source, paid_at=_PAID_AT, **fields)


def _other_user(factory: RevelUserFactory, name: str) -> RevelUser:
    return factory.create_user(username=f"{name}@example.com", email=f"{name}@example.com")


def _invoice() -> PlatformFeeInvoice:
    (invoice,) = generate_invoices_for_period(*_PERIOD)
    return invoice


def _totals(invoice: PlatformFeeInvoice) -> dict[str, t.Any]:
    return {
        name: getattr(invoice, name)
        for name in (
            "fee_gross",
            "fee_net",
            "fee_vat",
            "fee_vat_rate",
            "reverse_charge",
            "total_tickets",
            "total_ticket_revenue",
            "total_subscription_payments",
            "total_subscription_revenue",
        )
    }


def _expected(
    gross: str,
    net: str,
    vat: str,
    *,
    tickets: int = 0,
    ticket_revenue: str = "0.00",
    subscriptions: int = 0,
    subscription_revenue: str = "0.00",
) -> dict[str, t.Any]:
    return {
        "fee_gross": Decimal(gross),
        "fee_net": Decimal(net),
        "fee_vat": Decimal(vat),
        "fee_vat_rate": Decimal("22.00"),
        "reverse_charge": False,
        "total_tickets": tickets,
        "total_ticket_revenue": Decimal(ticket_revenue),
        "total_subscription_payments": subscriptions,
        "total_subscription_revenue": Decimal(subscription_revenue),
    }


def _record_ids() -> set[t.Any]:
    return set(PlatformFeeRecord.objects.values_list("pk", flat=True))


def _post_invoice_paid(invoice: dict[str, t.Any]) -> None:
    """Post a signed ``invoice.paid`` event to the webhook URL, as Stripe does."""
    body = json.dumps(
        {
            "id": "evt_fee_records",
            "object": "event",
            "type": "invoice.paid",
            "livemode": False,
            "account": _ACCOUNT,
            "data": {"object": invoice},
        }
    )
    timestamp = int(time.time())
    signature = hmac.new(_SECRET.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    response = Client().post(
        "/api/stripe/webhook",
        data=body,
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE=f"t={timestamp},v1={signature}",
    )
    assert response.status_code == 200, response.content


@pytest.mark.django_db(transaction=True)
def test_the_fee_of_a_deleted_members_payment_is_invoiced(holder: RevelUser, organization: Organization) -> None:
    organization.stripe_account_id = _ACCOUNT
    organization.vat_country_code = "IT"
    organization.save(update_fields=["stripe_account_id", "vat_country_code"])
    _subscription(
        holder,
        organization,
        status=MembershipSubscription.SubscriptionStatus.PENDING,
        stripe_subscription_id="sub_fee_records",
    )
    start, end = int(_PAID_AT.timestamp()), int((_PAID_AT + timedelta(days=30)).timestamp())
    _post_invoice_paid(
        {
            "id": "in_fee_records",
            "object": "invoice",
            "billing_reason": "subscription_create",
            "amount_paid": 4137,
            "amount_due": 4137,
            "currency": "eur",
            "parent": {"subscription_details": {"subscription": "sub_fee_records", "metadata": {}}},
            "payments": {
                "data": [
                    {
                        "payment": {
                            "type": "payment_intent",
                            "payment_intent": {"id": "pi_fee_records", "application_fee_amount": 793},
                        }
                    }
                ]
            },
            "lines": {"data": [{"amount": 4137, "period": {"start": start, "end": end}}]},
        }
    )
    payment = MembershipPayment.objects.get(stripe_invoice_id="in_fee_records")
    assert payment.platform_fee == Decimal("7.93")
    MembershipPayment.objects.filter(pk=payment.pk).update(created_at=_PAID_AT)

    delete_through_api(holder)

    assert not MembershipPayment.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert record.pk == payment.pk
    assert record.organization_id == organization.pk
    assert record.source == PlatformFeeRecord.Source.MEMBERSHIP
    assert record.status == PlatformFeeRecord.Status.SUCCEEDED
    assert record.paid_at == _PAID_AT
    assert record.stripe_invoice_id == "in_fee_records"
    assert record.stripe_payment_intent_id == "pi_fee_records"
    assert _totals(_invoice()) == _expected("7.93", "6.50", "1.43", subscriptions=1, subscription_revenue="41.37")


@pytest.mark.django_db(transaction=True)
def test_the_fee_of_a_deleted_cancelled_tickets_payment_is_invoiced(
    holder: RevelUser, organization: Organization, ended_event_factory: Factory
) -> None:
    payment = _ticket_payment(holder, ended_event_factory(_UPCOMING), _fees("23.19", "3.41", "2.80", "0.61"))

    delete_through_api(holder)

    assert not Payment.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert record.pk == payment.pk
    assert record.organization_id == organization.pk
    assert record.source == PlatformFeeRecord.Source.TICKET
    assert record.status == PlatformFeeRecord.Status.SUCCEEDED
    assert record.paid_at == _PAID_AT
    assert record.currency == "EUR"
    assert record.stripe_payment_intent_id == payment.stripe_payment_intent_id
    assert _totals(_invoice()) == _expected("3.41", "2.80", "0.61", tickets=1, ticket_revenue="23.19")


def test_live_payments_and_records_share_one_invoice_and_one_split(
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
) -> None:
    event = ended_event_factory(_UPCOMING)
    buyer = _other_user(revel_user_factory, "live-buyer")
    member = _other_user(revel_user_factory, "live-member")
    _ticket_payment(buyer, event, _fees("11.13", "1.01", "0.83", "0.18"), ticket_status=Ticket.TicketStatus.ACTIVE)
    _membership_payment(_subscription(member, organization), _fees("13.17", "2.03", "1.66", "0.37"))
    _ticket_payment(holder, event, _fees("17.19", "4.07", "3.34", "0.73"))
    _membership_payment(_subscription(holder, organization), _fees("19.23", "8.11", "6.65", "1.46"))
    delete_user_account(str(holder.pk))
    assert PlatformFeeRecord.objects.count() == 2

    with patch("events.service.invoice_service.render_pdf", return_value=b"%PDF-1.4") as render:
        invoice = _invoice()
        render_invoice_pdf(invoice)

    assert _totals(invoice) == _expected(
        "15.22",
        "12.48",
        "2.74",
        tickets=2,
        ticket_revenue="28.32",
        subscriptions=2,
        subscription_revenue="32.40",
    )
    assert render.call_count == 2
    for call in render.call_args_list:  # at issue time, then recomputed from the period's rows
        context = call.args[1]
        assert (context["ticket_fee_net"], context["membership_fee_net"]) == (Decimal("4.17"), Decimal("8.31"))


@pytest.mark.parametrize("source", [PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.MEMBERSHIP])
def test_a_normal_rate_record_breaks_the_reverse_charge_of_live_payments(
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
    source: str,
) -> None:
    buyer = _other_user(revel_user_factory, "rc-buyer")
    values = _fees("11.13", "1.01", "1.01", "0.00", rate="0.00")
    _ticket_payment(buyer, ended_event_factory(_UPCOMING), {**values, "platform_fee_reverse_charge": True})
    _record(organization, _fees("17.19", "4.07", "3.42", "0.65", rate="19.00"), source=source)

    invoice = _invoice()

    assert invoice.reverse_charge is False
    assert invoice.fee_vat_rate == Decimal("19.00")


def test_records_alone_can_make_an_invoice_reverse_charge(organization: Organization) -> None:
    values = _fees("17.19", "4.07", "4.07", "0.00", rate="0.00")
    _record(organization, values, platform_fee_reverse_charge=True)

    invoice = _invoice()

    assert invoice.reverse_charge is True
    assert invoice.fee_vat_rate == Decimal("0.00")


def test_records_count_for_the_dominant_vat_rate(
    organization: Organization, ended_event_factory: Factory, revel_user_factory: RevelUserFactory
) -> None:
    buyer = _other_user(revel_user_factory, "rate-buyer")
    _ticket_payment(buyer, ended_event_factory(_UPCOMING), _fees("11.13", "1.01", "0.85", "0.16", rate="19.00"))
    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    _record(organization, _fees("19.23", "8.11", "6.65", "1.46"), source=PlatformFeeRecord.Source.MEMBERSHIP)

    assert _invoice().fee_vat_rate == Decimal("22.00")


def test_records_are_billed_in_the_month_of_their_payment_in_the_site_time_zone(organization: Organization) -> None:
    """Both kinds of record on each side of both ends of May; every fee has its own cent amount."""

    local_times = {
        4: ["2026-04-14 12:00", "2026-04-30 23:59:59.999999"],
        5: ["2026-05-01 00:00", "2026-05-31 23:59:59.999999"],
        6: ["2026-06-01 00:00", "2026-06-14 12:00"],
    }
    moments = {
        month: [timezone.make_aware(datetime.fromisoformat(value)) for value in values]
        for month, values in local_times.items()
    }
    assert timezone.get_current_timezone_name() != "UTC"  # the ends of a month differ from the UTC ends
    fees: dict[tuple[int, str], Decimal] = {}
    cents = 1
    for month, instants in moments.items():
        for source in (PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.MEMBERSHIP):
            for paid_at in instants:
                fee = Decimal("1.00") + Decimal(cents) / 100
                cents *= 2  # every subset of the fees has its own sum
                record = _record(organization, _fees(str(fee * 10), str(fee), str(fee), "0.00"), source=source)
                PlatformFeeRecord.objects.filter(pk=record.pk).update(paid_at=paid_at)
                fees[month, source] = fees.get((month, source), Decimal("0.00")) + fee

    for month, last_day in ((5, 31), (4, 30), (6, 30)):
        (invoice,) = generate_invoices_for_period(date(2026, month, 1), date(2026, month, last_day))
        tickets = fees[month, PlatformFeeRecord.Source.TICKET]
        memberships = fees[month, PlatformFeeRecord.Source.MEMBERSHIP]
        assert (invoice.fee_gross, invoice.total_tickets, invoice.total_subscription_payments) == (
            tickets + memberships,
            2,
            2,
        ), month
        assert (invoice.total_ticket_revenue, invoice.total_subscription_revenue) == (tickets * 10, memberships * 10)


@pytest.mark.parametrize("deleted", ["buyer", "ticket_holder"])
def test_a_payment_for_another_persons_ticket_is_recorded_once(
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
    deleted: str,
) -> None:
    """A delete of either account removes the payment: through its buyer, or through its ticket."""
    buyer = _other_user(revel_user_factory, "fee-buyer")
    ticket_holder = _other_user(revel_user_factory, "fee-holder")
    payment = _ticket_payment(ticket_holder, ended_event_factory(_UPCOMING), _fees("17.19", "4.07", "3.34", "0.73"))
    Payment.objects.filter(pk=payment.pk).update(user=buyer)

    delete_user_account(str({"buyer": buyer, "ticket_holder": ticket_holder}[deleted].pk))

    assert not Payment.objects.exists()
    assert list(PlatformFeeRecord.objects.values_list("pk", "organization_id")) == [(payment.pk, organization.pk)]


@pytest.mark.django_db(transaction=True)
def test_a_refund_that_commits_while_the_buyers_deletion_waits_is_on_the_record(
    organization: Organization, ended_event_factory: Factory, revel_user_factory: RevelUserFactory
) -> None:
    """The deletion locks a payment of the account for another person's ticket before it copies it.

    A refund holds the payment row. Without the lock, the copy has the values from before the refund.
    """
    buyer = _other_user(revel_user_factory, "refund-buyer")
    ticket_holder = _other_user(revel_user_factory, "refund-holder")
    payment = _ticket_payment(ticket_holder, ended_event_factory(_UPCOMING), _fees("17.19", "4.07", "3.34", "0.73"))
    Payment.objects.filter(pk=payment.pk).update(user=buyer)
    locked, refund_now = threading.Event(), threading.Event()

    def refund() -> None:
        with transaction.atomic():
            Payment.objects.select_for_update(of=("self",)).get(pk=payment.pk)
            locked.set()
            assert refund_now.wait(timeout=20)
            Payment.objects.filter(pk=payment.pk).update(
                status=Payment.PaymentStatus.REFUNDED, refund_amount=Decimal("17.19")
            )

    runner = _Runner()
    runner.start("refund", refund)
    try:
        assert locked.wait(timeout=10), "the refund never locked the payment"
        _assert_waits_on_lock(runner.start("deletion", lambda: delete_user_account(str(buyer.pk))))
    finally:
        refund_now.set()
        runner.join()

    assert runner.outcome["refund"][0] == "ok", runner.outcome["refund"]
    assert runner.outcome["deletion"][0] == "ok", runner.outcome["deletion"]
    assert not Payment.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert (record.status, record.refund_amount) == (PlatformFeeRecord.Status.REFUNDED, Decimal("17.19"))


def test_records_in_two_currencies_make_one_invoice_for_each(organization: Organization) -> None:
    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    _record(organization, _fees("19.23", "8.11", "6.65", "1.46"), source=PlatformFeeRecord.Source.MEMBERSHIP)
    _record(organization, _fees("23.27", "7.17", "5.88", "1.29"), currency="USD")

    invoices = {invoice.currency: _totals(invoice) for invoice in generate_invoices_for_period(*_PERIOD)}

    assert invoices == {
        "EUR": _expected(
            "12.18", "9.99", "2.19", tickets=1, ticket_revenue="17.19", subscriptions=1, subscription_revenue="19.23"
        ),
        "USD": _expected("7.17", "5.88", "1.29", tickets=1, ticket_revenue="23.27"),
    }


def test_a_row_without_a_net_fee_counts_with_its_full_fee_beside_a_row_with_vat(organization: Organization) -> None:
    """A row from before the VAT fields has no net fee and no VAT: its fee is all net."""
    _record(organization, {"amount": Decimal("100.00"), "platform_fee": Decimal("10.00")})
    _record(organization, _fees("122.00", "12.20", "10.00", "2.20"))

    invoice = _invoice()

    assert (invoice.fee_gross, invoice.fee_net, invoice.fee_vat) == (
        Decimal("22.20"),
        Decimal("20.00"),
        Decimal("2.20"),
    )


def test_a_zero_fee_payment_counts_beside_a_record_with_a_fee(
    organization: Organization, ended_event_factory: Factory, revel_user_factory: RevelUserFactory
) -> None:
    buyer = _other_user(revel_user_factory, "zero-buyer")
    _ticket_payment(
        buyer,
        ended_event_factory(_UPCOMING),
        _fees("11.13", "0.00", "0.00", "0.00"),
        ticket_status=Ticket.TicketStatus.ACTIVE,
    )
    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))

    assert _totals(_invoice()) == _expected("4.07", "3.34", "0.73", tickets=2, ticket_revenue="28.32")


@pytest.mark.django_db(transaction=True)
def test_a_deletion_that_commits_during_the_invoice_run_does_not_count_a_fee_twice(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """The deletion moves the payment into a record right after the run first reads the payments."""
    payment = _ticket_payment(holder, ended_event_factory(_UPCOMING), _fees("17.19", "4.07", "3.34", "0.73"))
    errors: list[Exception] = []
    deletions: list[threading.Thread] = []

    def delete() -> None:
        try:
            delete_user_account(str(holder.pk))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions
            errors.append(exc)
        finally:
            connection.close()  # the connection of this thread

    def delete_after_first_read(
        execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any
    ) -> t.Any:
        result = execute(sql, params, many, context)
        if not deletions and "SELECT" in sql and 'FROM "events_payment"' in sql:
            deletions.append(threading.Thread(target=delete, daemon=True))
            deletions[0].start()
            deletions[0].join(timeout=30)
            assert not deletions[0].is_alive(), "the deletion did not finish"
        return result

    with connection.execute_wrapper(delete_after_first_read):
        invoice = _invoice()

    assert deletions and not errors, errors
    assert not Payment.objects.exists()
    assert _record_ids() == {payment.pk}
    assert _totals(invoice) == _expected("4.07", "3.34", "0.73", tickets=1, ticket_revenue="17.19")


def test_a_kept_ticket_keeps_its_payment_and_gets_no_record(holder: RevelUser, ended_event_factory: Factory) -> None:
    event = ended_event_factory(_UPCOMING)
    kept = _ticket_payment(
        holder, event, _fees("11.13", "1.01", "0.83", "0.18"), ticket_status=Ticket.TicketStatus.ACTIVE
    )
    removed = _ticket_payment(holder, event, _fees("17.19", "4.07", "3.34", "0.73"))

    delete_user_account(str(holder.pk))

    assert list(Payment.objects.values_list("pk", flat=True)) == [kept.pk]
    assert _record_ids() == {removed.pk}
    assert _totals(_invoice()) == _expected("5.08", "4.17", "0.91", tickets=2, ticket_revenue="28.32")


def test_only_succeeded_and_refunded_payments_with_a_fee_get_a_record(
    holder: RevelUser, organization: Organization, ended_event_factory: Factory
) -> None:
    event = ended_event_factory(_UPCOMING)
    status = Payment.PaymentStatus
    refund = {"refund_amount": Decimal("6.37")}
    zero = _fees("10.01", "0.00", "0.00", "0.00")
    _ticket_payment(holder, event, zero)
    _ticket_payment(holder, event, _fees("12.03", "2.21", "1.81", "0.40"), status=status.PENDING)
    _ticket_payment(holder, event, _fees("14.05", "3.31", "2.71", "0.60"), status=status.FAILED)
    refunded_ticket = _ticket_payment(
        holder, event, {**_fees("16.07", "4.41", "3.61", "0.80"), **refund}, status=status.REFUNDED
    )
    never_collected = _ticket_payment(holder, event, _fees("20.11", "5.03", "4.12", "0.91"), status=status.REFUNDED)
    Payment.objects.filter(pk=never_collected.pk).update(stripe_payment_intent_id=None)
    ticket = _ticket_payment(holder, event, _fees("18.09", "5.51", "4.52", "0.99"))

    subscription = _subscription(holder, organization)
    membership_status = MembershipPayment.PaymentStatus
    _membership_payment(subscription, zero)
    _membership_payment(subscription, _fees("22.13", "6.61", "5.42", "1.19"), status=membership_status.PENDING)
    _membership_payment(subscription, _fees("24.15", "7.71", "6.32", "1.39"), status=membership_status.FAILED)
    refunded_membership = _membership_payment(
        subscription,
        {**_fees("26.17", "8.81", "7.22", "1.59"), **refund},
        status=membership_status.REFUNDED,
    )
    membership = _membership_payment(subscription, _fees("28.19", "9.91", "8.12", "1.79"))

    delete_user_account(str(holder.pk))

    assert dict(PlatformFeeRecord.objects.values_list("pk", "status")) == {
        refunded_ticket.pk: PlatformFeeRecord.Status.REFUNDED,
        never_collected.pk: PlatformFeeRecord.Status.REFUNDED,
        refunded_membership.pk: PlatformFeeRecord.Status.REFUNDED,
        ticket.pk: PlatformFeeRecord.Status.SUCCEEDED,
        membership.pk: PlatformFeeRecord.Status.SUCCEEDED,
    }
    assert PlatformFeeRecord.objects.get(pk=refunded_ticket.pk).refund_amount == Decimal("6.37")
    # The refunded ones count too, except the ticket payment that Stripe never confirmed.
    assert _totals(_invoice()) == _expected(
        "28.64",
        "23.47",
        "5.17",
        tickets=2,
        ticket_revenue="34.16",
        subscriptions=2,
        subscription_revenue="54.36",
    )


def test_a_second_run_of_the_writer_adds_nothing(
    holder: RevelUser, organization: Organization, ended_event_factory: Factory
) -> None:
    _ticket_payment(holder, ended_event_factory(_UPCOMING), _fees("17.19", "4.07", "3.34", "0.73"))
    _membership_payment(_subscription(holder, organization), _fees("19.23", "8.11", "6.65", "1.46"))

    with transaction.atomic():
        assert record_fees_of_removed_payments(holder, None) == 2
    first = list(PlatformFeeRecord.objects.order_by("pk").values())
    with transaction.atomic():
        record_fees_of_removed_payments(holder, None)

    assert len(first) == 2
    assert list(PlatformFeeRecord.objects.order_by("pk").values()) == first


def test_a_force_full_delete_records_the_fee_of_a_valid_ticket(holder: RevelUser, ended_event_factory: Factory) -> None:
    payment = _ticket_payment(
        holder,
        ended_event_factory(_UPCOMING),
        _fees("17.19", "4.07", "3.34", "0.73"),
        ticket_status=Ticket.TicketStatus.ACTIVE,
    )

    delete_user_account(str(holder.pk), force_full_delete=True)

    assert not RevelUser.objects.filter(pk=holder.pk).exists()
    assert not Payment.objects.exists()
    assert _record_ids() == {payment.pk}


def test_a_record_holds_no_name_email_or_user_id(
    organization: Organization, ended_event_factory: Factory, revel_user_factory: RevelUserFactory
) -> None:
    user = revel_user_factory.create_user(
        username="zzmark-username@example.com",
        email="zzmark-username@example.com",
        first_name="Zzmarkfirst",
        last_name="Zzmarklast",
        preferred_name="Zzmarkpreferred",
        pronouns="zzmarkpro",
        phone_number="+436609876543",
        bio="zzmark bio",
    )
    snapshot = {"billing_name": "zzmark billing", "address": "zzmark street", "email": "zzmark-bill@example.com"}
    payment = _ticket_payment(
        user,
        ended_event_factory(_UPCOMING),
        {
            **_fees("17.19", "4.07", "3.34", "0.73"),
            "buyer_billing_snapshot": snapshot,
            "raw_response": {"customer_details": {"name": "zzmark raw"}},
            "refund_failure_reason": "zzmark failure",
        },
    )
    Ticket.objects.filter(pk=payment.ticket_id).update(
        guest_name="zzmark guest", holder_email="zzmark-holder@example.com"
    )
    _membership_payment(
        _subscription(user, organization),
        _fees("19.23", "8.11", "6.65", "1.46"),
        notes="zzmark notes",
        raw_response={"customer_email": "zzmark-invoice@example.com"},
        recorded_by=user,
    )
    markers = ("zzmark", "436609876543", str(user.pk), user.pk.hex)

    delete_user_account(str(user.pk))

    records = list(PlatformFeeRecord.objects.all())
    assert len(records) == 2
    for record in records:
        for field in PlatformFeeRecord._meta.concrete_fields:
            value = str(getattr(record, field.attname)).lower()
            assert not [marker for marker in markers if marker in value], f"{field.name} holds {value!r}"
    names = [field.name for field in PlatformFeeRecord._meta.get_fields()]
    assert not [name for name in names if any(word in name for word in ("session", "user", "name", "email"))]


def test_another_persons_data_export_holds_nothing_of_a_record(
    holder: RevelUser, organization: Organization, ended_event_factory: Factory
) -> None:
    _ticket_payment(
        holder,
        ended_event_factory(_UPCOMING),
        _fees("17.19", "4.07", "3.34", "0.73"),
    )
    _membership_payment(
        _subscription(holder, organization),
        _fees("19.23", "8.11", "6.65", "1.46"),
        stripe_invoice_id="in_fee_export",
        stripe_payment_intent_id="pi_fee_export",
    )
    delete_user_account(str(holder.pk))
    records = list(PlatformFeeRecord.objects.all())
    assert len(records) == 2
    owner = organization.owner

    export = gdpr.generate_user_data_export(owner)
    with zipfile.ZipFile(BytesIO(export.file.read())) as archive:
        raw = archive.read("revel_user_data.json").decode()

    assert owner.email in raw  # the export has content
    values = [
        value
        for record in records
        for value in (
            str(record.pk),
            record.stripe_payment_intent_id,
            record.stripe_invoice_id,
        )
        if value
    ]
    assert {"in_fee_export", "pi_fee_export"} <= set(values)
    assert not [value for value in values if value in raw]


def test_a_record_without_an_organization_is_on_no_invoice(organization: Organization) -> None:
    _record(None, _fees("19.23", "8.11", "6.65", "1.46"))
    _record(None, _fees("21.25", "9.13", "7.48", "1.65"), source=PlatformFeeRecord.Source.MEMBERSHIP)
    _record(None, _fees("23.27", "7.17", "5.88", "1.29"), currency="USD")
    assert generate_invoices_for_period(*_PERIOD) == []

    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    invoice = _invoice()

    assert invoice.organization_id == organization.pk
    assert _totals(invoice) == _expected("4.07", "3.34", "0.73", tickets=1, ticket_revenue="17.19")


def test_a_rerender_after_the_organization_is_deleted_uses_the_stored_counts(organization: Organization) -> None:
    """Records without an organization belong to no invoice, also to one whose organization is gone too."""
    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    _record(organization, _fees("19.23", "8.11", "6.65", "1.46"), source=PlatformFeeRecord.Source.MEMBERSHIP)
    invoice = _invoice()
    organization.delete()
    invoice.refresh_from_db()
    assert invoice.organization_id is None
    _record(None, _fees("91.01", "80.00", "65.57", "14.43"))

    with patch("events.service.invoice_service.render_pdf", return_value=b"%PDF-1.4") as render:
        render_invoice_pdf(invoice)

    context = render.call_args.args[1]
    # 9.99 net, split by the stored counts: one ticket and one membership payment.
    assert (context["ticket_fee_net"], context["membership_fee_net"]) == (Decimal("5.00"), Decimal("4.99"))


@pytest.mark.parametrize("keeps_a_ticket", [True, False], ids=["erased_in_place", "full_delete"])
def test_a_handed_back_subscription_keeps_its_payments_and_gets_no_record(
    holder: RevelUser, organization: Organization, ended_event_factory: Factory, keeps_a_ticket: bool
) -> None:
    tier = MembershipTier.objects.create(organization=organization, name="Hand Back")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Yearly",
        price=Decimal("10"),
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )
    entry = MembershipRecord.objects.create(
        organization=organization,
        user=None,
        full_name="Pat Register",
        email="pat@example.com",
        tier=tier,
        tier_name=tier.name,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
        invite_token="tok",
    )
    subscription = MembershipSubscription.objects.create(
        plan=plan, organization=organization, record=entry, status=MembershipSubscription.SubscriptionStatus.ACTIVE
    )
    kept_payment = _membership_payment(subscription, _fees("19.23", "8.11", "6.65", "1.46"))
    link_record(entry, holder, token="tok")
    event = ended_event_factory(_UPCOMING)
    if keeps_a_ticket:
        make_ticket(holder, event)
    removed = _ticket_payment(holder, event, _fees("17.19", "4.07", "3.34", "0.73"))

    delete_user_account(str(holder.pk))

    assert MembershipPayment.objects.get(pk=kept_payment.pk).subscription_id == subscription.pk
    assert _record_ids() == {removed.pk}


@pytest.mark.django_db(transaction=True)
def test_a_renewal_that_commits_while_the_copy_waits_is_recorded(holder: RevelUser, organization: Organization) -> None:
    """The invoice webhook holds the subscription lock and inserts a renewal while the deletion waits for it.

    The subscription is CANCELLED, so the subscription cancel before the deletion transaction takes no lock
    on it: the first statement that waits is the lock of the fee copy.
    """
    subscription = _subscription(holder, organization)
    first = _membership_payment(subscription, _fees("19.23", "8.11", "6.65", "1.46"))
    locked, insert_now = threading.Event(), threading.Event()
    statements: list[str] = []
    renewals: list[t.Any] = []

    def renew() -> None:
        with transaction.atomic():
            row = MembershipSubscription.objects.select_for_update(of=("self",)).get(pk=subscription.pk)
            locked.set()
            assert insert_now.wait(timeout=20)
            renewals.append(_membership_payment(row, _fees("21.25", "9.13", "7.48", "1.65")).pk)

    def track(execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        statements.append(sql)  # before the call: a blocked statement is then the last one
        return execute(sql, params, many, context)

    def delete() -> None:
        with connection.execute_wrapper(track):
            delete_user_account(str(holder.pk))

    runner = _Runner()
    runner.start("renewal", renew)
    try:
        assert locked.wait(timeout=10), "the renewal never locked the subscription"
        deletion = runner.start("deletion", delete)
        _assert_waits_on_lock(deletion)
        waiting = statements[-1]
        assert "FOR UPDATE" in waiting and 'FROM "events_membershipsubscription"' in waiting, waiting
        assert any("FOR UPDATE" in sql and 'FROM "events_membershippayment"' in sql for sql in statements[:-1])
    finally:
        insert_now.set()
        runner.join()

    assert runner.outcome["renewal"][0] == "ok", runner.outcome["renewal"]
    assert runner.outcome["deletion"][0] == "ok", runner.outcome["deletion"]
    assert not MembershipPayment.objects.exists()
    assert sorted(PlatformFeeRecord.objects.values_list("pk", flat=True)) == sorted([first.pk, *renewals])
    assert _totals(_invoice()) == _expected("17.24", "14.13", "3.11", subscriptions=2, subscription_revenue="40.48")


@pytest.mark.django_db(transaction=True)
def test_a_partial_refund_of_a_new_renewal_is_on_the_record(holder: RevelUser, organization: Organization) -> None:
    """A renewal commits after the first payment lock, and a refund holds its row when the copy reads it."""
    subscription = _subscription(holder, organization)
    copy_started, row_held, refund_now = threading.Event(), threading.Event(), threading.Event()
    statements: list[str] = []

    def renew_and_refund() -> None:
        assert copy_started.wait(timeout=20)
        renewal = _membership_payment(subscription, _fees("21.25", "9.13", "7.48", "1.65"))
        with transaction.atomic():
            MembershipPayment.objects.select_for_update(of=("self",)).get(pk=renewal.pk)
            row_held.set()
            assert refund_now.wait(timeout=20)
            MembershipPayment.objects.filter(pk=renewal.pk).update(refund_amount=Decimal("5.25"))

    def pause_before_the_subscription_lock(
        execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any
    ) -> t.Any:
        payments_locked = any("FOR UPDATE" in s and 'FROM "events_membershippayment"' in s for s in statements)
        if payments_locked and "FOR UPDATE" in sql and 'FROM "events_membershipsubscription"' in sql:
            copy_started.set()
            assert row_held.wait(timeout=20), "the refund never locked the renewal"
        statements.append(sql)
        return execute(sql, params, many, context)

    def delete() -> None:
        with connection.execute_wrapper(pause_before_the_subscription_lock):
            delete_user_account(str(holder.pk))

    runner = _Runner()
    runner.start("refund", renew_and_refund)
    try:
        deletion = runner.start("deletion", delete)
        assert row_held.wait(timeout=20), "the refund never locked the renewal"
        _assert_waits_on_lock(deletion)
    finally:
        refund_now.set()
        runner.join()

    assert runner.outcome["refund"][0] == "ok", runner.outcome["refund"]
    assert runner.outcome["deletion"][0] == "ok", runner.outcome["deletion"]
    assert not MembershipPayment.objects.exists()
    assert PlatformFeeRecord.objects.get().refund_amount == Decimal("5.25")


def test_every_cascade_path_to_a_payment_is_decided() -> None:
    """A delete along one of these foreign keys removes payments, and their fees with them."""
    seen: set[type[Model]] = set()
    todo: list[type[Model]] = [Payment, MembershipPayment]
    paths: set[str] = set()
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        for field in model._meta.concrete_fields:
            if field.is_relation and getattr(field.remote_field, "on_delete", None) is CASCADE:
                target = t.cast(type[Model], field.related_model)
                paths.add(f"{model._meta.label}.{field.name}")
                if target not in (RevelUser, Organization):
                    todo.append(target)

    assert paths == {
        "events.Event.event_series",
        "events.Event.organization",
        "events.EventSeries.organization",
        "events.MembershipPayment.subscription",
        "events.MembershipSubscription.organization",
        "events.MembershipSubscription.user",
        "events.Payment.ticket",
        "events.Payment.user",
        "events.Ticket.event",
        "events.Ticket.tier",
        "events.Ticket.user",
        "events.TicketTier.event",
    }, (
        "The CASCADE paths to Payment and MembershipPayment changed. Decide if "
        "record_fees_of_removed_payments must run before a delete along the new path, then update this set."
    )


def _deletes_a_user(call: ast.Call) -> bool:
    """``user.delete()``, ``some_user.delete()``, ``self.user().delete()`` or a ``RevelUser`` queryset delete."""
    if not isinstance(call.func, ast.Attribute) or call.func.attr != "delete":
        return False
    receiver: ast.expr = call.func.value
    last = receiver.func if isinstance(receiver, ast.Call) else receiver
    name = last.attr if isinstance(last, ast.Attribute) else last.id if isinstance(last, ast.Name) else ""
    if name in ("user", "users") or name.endswith(("_user", "_users")):
        return True
    return any(isinstance(node, ast.Name) and node.id == "RevelUser" for node in ast.walk(receiver))


def test_only_the_deletion_task_deletes_a_user() -> None:
    """Another user delete would skip the fee records. A delete through a neutral name is not seen here."""
    root = Path(django_settings.BASE_DIR)
    found: set[str] = set()
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts
        if {"tests", "commands", "migrations", ".venv"} & set(parts) or path.name.startswith(("test_", "conftest")):
            continue
        tree = ast.parse(path.read_text())
        if any(isinstance(node, ast.Call) and _deletes_a_user(node) for node in ast.walk(tree)):
            found.add("/".join(parts))

    assert found == {"accounts/tasks/gdpr.py"}
