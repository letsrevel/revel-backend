"""The referral payout counts the same platform fees as the monthly fee invoice.

This includes refunded payments and the records of payments that an account deletion removed.
"""

import threading
import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Referral, ReferralCode, ReferralPayout, RevelUser
from accounts.tasks.gdpr import delete_user_account
from common.models import ExchangeRate
from conftest import RevelUserFactory
from events.models import (
    Event,
    MembershipPayment,
    Organization,
    Payment,
    PlatformFeeRecord,
    Ticket,
)
from events.service.referral_payout_service import calculate_payouts_for_period
from events.tests.test_account_erasure.test_platform_fee_records import (
    _PAID_AT,
    _PERIOD,
    _UPCOMING,
    _fees,
    _invoice,
    _membership_payment,
    _other_user,
    _record,
    _subscription,
    _ticket_payment,
    outside_services,  # noqa: F401 - autouse fixture
    site_settings,  # noqa: F401 - autouse fixture
)

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]

_TICKET = PlatformFeeRecord.Source.TICKET
_MEMBERSHIP = PlatformFeeRecord.Source.MEMBERSHIP


@pytest.fixture(autouse=True)
def rates() -> None:
    """One known rate, so that the converted amounts are exact."""
    ExchangeRate.objects.all().delete()
    ExchangeRate.objects.create(base="EUR", date=_PERIOD[1], rates={"USD": 1.25})


@pytest.fixture
def referral(organization: Organization, revel_user_factory: RevelUserFactory) -> Referral:
    """A referral with a 15% share that ``organization`` is pinned to."""
    referrer = _other_user(revel_user_factory, "fee-referrer")
    referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="FEEREF"),
        referred_user=organization.owner,
        revenue_share_percent=Decimal("15.00"),
    )
    organization.refresh_from_db()
    assert organization.referral_id == referral.pk
    return referral


def _pay(
    source: str,
    user: RevelUser,
    organization: Organization,
    event_factory: Factory,
    values: dict[str, t.Any],
    *,
    status: str = "succeeded",
) -> Payment | MembershipPayment:
    """A live ticket or membership payment of ``user`` in the period, which a deletion removes."""
    if source == _TICKET:
        return _ticket_payment(user, event_factory(_UPCOMING), values, status=status)
    return _membership_payment(_subscription(user, organization), values, status=status)


def _run() -> tuple[Decimal, Decimal]:
    """Run the payouts of the period and return the net fees and the share."""
    assert calculate_payouts_for_period(*_PERIOD) == {"created": 1, "skipped": 0}
    payout = ReferralPayout.objects.get()
    return payout.net_platform_fees, payout.payout_amount


_BY_SOURCE = pytest.mark.parametrize(
    ("source", "values", "net", "share"),
    [
        (_TICKET, _fees("17.19", "4.07", "3.34", "0.73"), Decimal("3.34"), Decimal("0.50")),
        (_MEMBERSHIP, _fees("19.23", "8.11", "6.65", "1.46"), Decimal("6.65"), Decimal("1.00")),
    ],
    ids=["ticket", "membership"],
)


@_BY_SOURCE
def test_the_fee_of_a_refunded_payment_counts(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    source: str,
    values: dict[str, t.Any],
    net: Decimal,
    share: Decimal,
) -> None:
    _pay(source, holder, organization, ended_event_factory, values, status="refunded")

    assert _run() == (net, share)


@pytest.mark.parametrize("status", ["succeeded", "refunded"])
@_BY_SOURCE
def test_the_fee_of_a_deleted_buyers_payment_counts(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    source: str,
    values: dict[str, t.Any],
    net: Decimal,
    share: Decimal,
    status: str,
) -> None:
    payment = _pay(source, holder, organization, ended_event_factory, values, status=status)
    delete_user_account(str(holder.pk))
    assert not Payment.objects.exists() and not MembershipPayment.objects.exists()
    assert list(PlatformFeeRecord.objects.values_list("pk", "status")) == [(payment.pk, status)]

    assert _run() == (net, share)


def test_two_currencies_are_converted_and_summed(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
) -> None:
    """EUR: 0.83 live + 6.65 record. USD at 1.25: 4.15 live (3.32) + 2.35 record (1.88)."""
    event = ended_event_factory(_UPCOMING)
    _ticket_payment(holder, event, _fees("11.13", "1.01", "0.83", "0.18"))
    _record(organization, _fees("19.23", "8.11", "6.65", "1.46"), source=_MEMBERSHIP)
    usd = _membership_payment(_subscription(holder, organization), _fees("23.27", "5.06", "4.15", "0.91"))
    MembershipPayment.objects.filter(pk=usd.pk).update(currency="USD")
    _record(organization, _fees("17.19", "2.87", "2.35", "0.52"), currency="USD")

    assert _run() == (Decimal("12.68"), Decimal("1.90"))


def test_a_currency_is_converted_once(referral: Referral, holder: RevelUser, organization: Organization) -> None:
    """2.06 USD at 1.25 is 1.65 EUR; two conversions of 1.03 USD give 1.64."""
    live = _membership_payment(_subscription(holder, organization), _fees("9.13", "1.26", "1.03", "0.23"))
    MembershipPayment.objects.filter(pk=live.pk).update(currency="USD")
    _record(organization, _fees("9.13", "1.26", "1.03", "0.23"), currency="USD")

    assert _run() == (Decimal("1.65"), Decimal("0.25"))


def test_the_payout_base_equals_the_net_fee_of_the_invoice(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
) -> None:
    """Records: 3.34 + 6.65. Live: 0.83 + 1.66, 0.31 without a net fee, 4.52 refunded."""
    event = ended_event_factory(_UPCOMING)
    _ticket_payment(holder, event, _fees("17.19", "4.07", "3.34", "0.73"))
    _membership_payment(_subscription(holder, organization), _fees("19.23", "8.11", "6.65", "1.46"))
    delete_user_account(str(holder.pk))
    assert PlatformFeeRecord.objects.count() == 2

    buyer = _other_user(revel_user_factory, "live-buyer")
    active = Ticket.TicketStatus.ACTIVE
    _ticket_payment(buyer, event, _fees("11.13", "1.01", "0.83", "0.18"), ticket_status=active)
    _membership_payment(_subscription(buyer, organization), _fees("13.17", "2.03", "1.66", "0.37"))
    _ticket_payment(
        buyer, event, {"amount": Decimal("7.07"), "platform_fee": Decimal("0.31"), "platform_fee_net": None}
    )
    _ticket_payment(buyer, event, _fees("18.09", "5.51", "4.52", "0.99"), status=Payment.PaymentStatus.REFUNDED)

    net, share = _run()

    assert net == _invoice().fee_net == Decimal("17.31")
    assert share == Decimal("2.60")


def _refunded_without_intent(
    holder: RevelUser, organization: Organization, event: Event, factory: RevelUserFactory
) -> None:
    payment = _ticket_payment(
        holder, event, _fees("17.19", "4.07", "3.34", "0.73"), status=Payment.PaymentStatus.REFUNDED
    )
    Payment.objects.filter(pk=payment.pk).update(stripe_payment_intent_id=None)


def _record_without_organization(
    holder: RevelUser, organization: Organization, event: Event, factory: RevelUserFactory
) -> None:
    _record(None, _fees("17.19", "4.07", "3.34", "0.73"))
    _record(None, _fees("19.23", "8.11", "6.65", "1.46"), source=_MEMBERSHIP)


def _record_of_unpinned_organization(
    holder: RevelUser, organization: Organization, event: Event, factory: RevelUserFactory
) -> None:
    other = Organization.objects.create(name="Unpinned", owner=_other_user(factory, "unpinned-owner"))
    assert other.referral_id is None
    _record(other, _fees("17.19", "4.07", "3.34", "0.73"))


def _record_outside_period(
    holder: RevelUser, organization: Organization, event: Event, factory: RevelUserFactory
) -> None:
    record = _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    PlatformFeeRecord.objects.filter(pk=record.pk).update(paid_at=_PAID_AT + timedelta(days=31))


@pytest.mark.parametrize(
    "add_excluded_row",
    [
        _refunded_without_intent,
        _record_without_organization,
        _record_of_unpinned_organization,
        _record_outside_period,
    ],
)
def test_a_row_that_does_not_count(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
    add_excluded_row: t.Callable[[RevelUser, Organization, Event, RevelUserFactory], None],
) -> None:
    event = ended_event_factory(_UPCOMING)
    _ticket_payment(holder, event, _fees("11.13", "1.01", "0.83", "0.18"))
    add_excluded_row(holder, organization, event, revel_user_factory)

    assert _run() == (Decimal("0.83"), Decimal("0.12"))


def test_an_existing_payout_is_not_calculated_again(
    referral: Referral,
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
) -> None:
    event = ended_event_factory(_UPCOMING)
    _ticket_payment(holder, event, _fees("17.19", "4.07", "3.34", "0.73"))
    buyer = _other_user(revel_user_factory, "kept-buyer")
    kept = _ticket_payment(buyer, event, _fees("11.13", "1.01", "0.83", "0.18"))
    assert _run() == (Decimal("4.17"), Decimal("0.63"))
    before = ReferralPayout.objects.values().get()

    delete_user_account(str(holder.pk))
    Payment.objects.filter(pk=kept.pk).update(status=Payment.PaymentStatus.REFUNDED)
    # A late row: a new calculation would give another amount.
    _record(organization, _fees("19.23", "8.11", "6.65", "1.46"), source=_MEMBERSHIP)

    assert calculate_payouts_for_period(*_PERIOD) == {"created": 0, "skipped": 1}
    assert ReferralPayout.objects.values().get() == before


@pytest.mark.django_db(transaction=True)
def test_a_deletion_that_commits_during_the_payout_run_does_not_count_a_fee_twice(
    referral: Referral, holder: RevelUser, ended_event_factory: Factory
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
        amounts = _run()

    assert deletions and not errors, errors
    assert not Payment.objects.exists()
    assert list(PlatformFeeRecord.objects.values_list("pk", flat=True)) == [payment.pk]
    assert amounts == (Decimal("3.34"), Decimal("0.50"))


def test_one_statement_reads_the_fees_of_a_referral(referral: Referral, organization: Organization) -> None:
    _record(organization, _fees("17.19", "4.07", "3.34", "0.73"))
    tables = ('"events_payment"', '"events_membershippayment"', '"events_platformfeerecord"')

    with CaptureQueriesContext(connection) as captured:
        _run()

    reads = [
        query["sql"]
        for query in captured.captured_queries
        if "SELECT" in query["sql"] and any(f"FROM {table}" in query["sql"] for table in tables)
    ]
    assert len(reads) == 1, reads
    assert all(f"FROM {table}" in reads[0] for table in tables)
