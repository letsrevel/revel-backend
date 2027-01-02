"""The organization summary and the operator recap keep their money totals after an account deletion (#2140).

Each test compares them with fixed amounts and with the revenue report of the same period, before and after.
"""

import typing as t
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Event,
    MembershipPayment,
    Organization,
    Payment,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.service import admin_recap_service, collected_money
from events.service.platform_fee_sources import period_bounds
from events.service.revenue_aggregation import ReportScope, build_revenue_report_data
from events.tests.test_account_erasure.test_sale_records import (
    _at,
    _delete,
    _membership,
    _online,
    _payment,
    _refund,
    _ticket,
    outside_services,  # noqa: F401  (autouse fixture)
)
from webhooks.service import org_summary

pytestmark = pytest.mark.django_db

D = Decimal
Money = dict[str, Decimal]
Period = tuple[date, date]

_JANUARY = (date(2025, 1, 1), date(2025, 1, 31))
_MARCH = (date(2025, 3, 1), date(2025, 3, 31))
_APRIL = (date(2025, 4, 1), date(2025, 4, 30))


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.vat_rate = D("20.00")
    organization.vat_country_code = "AT"
    organization.save(update_fields=["vat_rate", "vat_country_code"])
    return organization


@pytest.fixture
def old_event(org: Organization, ended_event_factory: t.Callable[[timedelta], Event]) -> Event:
    """An event that ended long enough ago for its tickets to go with the account."""
    return ended_event_factory(timedelta(days=200))


def _summary(org: Organization, period: Period) -> tuple[Money, int, Money]:
    """Gross, number of refunds and refunded amounts of the organization summary."""
    summary = org_summary.build_org_summary(org, *period_bounds(*period), timezone.now())
    return (
        {a.currency: a.amount for a in summary.gross},
        summary.refunds,
        {a.currency: a.amount for a in summary.refunded},
    )


def _recap(period: Period) -> tuple[int, Money, int, Money]:
    """Count and amounts of the ticket payments, then of the membership payments, of the operator recap."""
    start, end = period_bounds(*period)
    recap = admin_recap_service.build_daily_recap(start=start, end=end)
    tickets, memberships = recap.payments, recap.membership_payments
    return tickets.count, tickets.by_currency, memberships.count, memberships.by_currency


def _report_online(org: Organization, period: Period) -> tuple[Money, Money]:
    """Gross and refunds of the online ticket sales, as the revenue report shows them."""
    gross: defaultdict[str, Decimal] = defaultdict(Decimal)
    refunded: defaultdict[str, Decimal] = defaultdict(Decimal)
    first, last = period
    for section in build_revenue_report_data(ReportScope(org, None, first, last)).sections:
        for row in section.transactions:
            if row.payment_id.startswith("offline:"):
                continue
            if first <= row.date <= last:
                gross[row.currency] += row.gross
            if row.refund_amount:
                refunded[row.currency] += row.refund_amount
    return dict(gross), dict(refunded)


def _report_memberships(org: Organization, period: Period) -> Money:
    report = build_revenue_report_data(ReportScope(org, None, *period))
    return {m.currency: m.gross for m in report.memberships}


def _usd(payment: Payment) -> Payment:
    Payment.objects.filter(pk=payment.pk).update(currency="USD")
    payment.refresh_from_db()
    return payment


def _record(source: str = PlatformFeeRecord.Source.TICKET, **values: t.Any) -> PlatformFeeRecord:
    """A sale record, written directly."""
    fields: dict[str, t.Any] = {
        "id": uuid.uuid4(),
        "source": source,
        "status": PlatformFeeRecord.Status.SUCCEEDED,
        "paid_at": _at(3),
        "sold_at": _at(3),
        "amount": D("10.00"),
        "currency": "EUR",
        "platform_fee": D("1.00"),
    }
    fields.update(values)
    return PlatformFeeRecord.objects.create(**fields)


def _record_refund(record: PlatformFeeRecord, amount: str, when: datetime) -> SaleRecordRefund:
    return SaleRecordRefund.objects.create(
        id=uuid.uuid4(),
        record=record,
        amount=D(amount),
        currency="EUR",
        status=Refund.RefundStatus.SUCCEEDED,
        succeeded_at=when,
    )


def _assert_live_rows_gone() -> None:
    assert not Payment.objects.exists()
    assert not Refund.objects.exists()
    assert not Ticket.objects.exists()
    assert not MembershipPayment.objects.exists()


def test_the_organization_summary_keeps_its_money_after_a_deletion(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    partly = _online(holder, old_event, "41.17")
    _refund(partly, "5.00", succeeded=_at(3, 12))
    _refund(partly, "1.25", updated=_at(3, 13))  # SUCCEEDED, from before succeeded_at existed
    _refund(partly, "7.00", succeeded=_at(4))  # a later period than the sale
    full = _usd(_online(holder, old_event, "20.50", status=Payment.PaymentStatus.REFUNDED))
    _refund(full, "20.50", succeeded=_at(3, 14))
    failed = _online(holder, old_event, "10.00")
    _refund(failed, "3.00", status=Refund.RefundStatus.FAILED, updated=_at(3, 15))
    _ticket(holder, old_event, method=TicketTier.PaymentMethod.OFFLINE, price="59.31")

    def check() -> None:
        march_gross = {"EUR": D("51.17"), "USD": D("20.50")}
        march_refunded = {"EUR": D("6.25"), "USD": D("20.50")}
        assert _summary(org, _MARCH) == (march_gross, 3, march_refunded)
        assert _report_online(org, _MARCH) == (march_gross, march_refunded)
        assert _summary(org, _APRIL) == ({}, 1, {"EUR": D("7.00")})
        assert _report_online(org, _APRIL) == ({}, {"EUR": D("7.00")})

    check()
    _delete(holder)
    _assert_live_rows_gone()
    check()


def test_the_operator_recap_keeps_its_money_after_a_deletion(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    _online(holder, old_event, "41.17")
    _usd(_online(holder, old_event, "20.50", status=Payment.PaymentStatus.REFUNDED))
    _membership(holder, org, "101.03")
    _membership(holder, org, "33.00", occurred_at=_at(1))  # handed over in January, recorded in March

    def check() -> None:
        tickets = {"EUR": D("41.17"), "USD": D("20.50")}
        assert _recap(_MARCH) == (2, tickets, 1, {"EUR": D("101.03")})
        assert _report_online(org, _MARCH)[0] == tickets
        assert _report_memberships(org, _MARCH) == {"EUR": D("101.03")}
        assert _recap(_JANUARY) == (0, {}, 1, {"EUR": D("33.00")})
        assert _report_memberships(org, _JANUARY) == {"EUR": D("33.00")}

    check()
    _delete(holder)
    _assert_live_rows_gone()
    check()


def test_a_pass_paid_online_with_a_ticket_on_an_offline_tier_is_not_online_money(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    ticket = _ticket(holder, old_event, method=TicketTier.PaymentMethod.OFFLINE, price="107.09")
    payment = _payment(ticket, "107.09")
    _refund(payment, "2.00", succeeded=_at(3))

    def check() -> None:
        assert _summary(org, _MARCH) == ({}, 0, {})
        assert _recap(_MARCH) == (0, {}, 0, {})
        assert _report_online(org, _MARCH) == ({}, {})
        (section,) = build_revenue_report_data(ReportScope(org, None, *_MARCH)).sections
        assert [row.gross for row in section.transactions] == [D("107.09")]  # the offline sale

    check()
    _delete(holder)
    _assert_live_rows_gone()
    assert PlatformFeeRecord.objects.filter(pk=payment.pk).exists()
    check()


def test_records_without_a_sale_or_of_others_do_not_count(
    org: Organization, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = Organization.objects.create(name="Other", slug="other", owner=revel_user_factory.create_user())
    membership = PlatformFeeRecord.Source.MEMBERSHIP
    for source in (PlatformFeeRecord.Source.TICKET, membership):
        _record(source, organization=org, sold_at=None, amount=D("1.00"))  # an old row with fee fields only
        _record_refund(_record(source, organization=other, amount=D("2.00")), "2.00", _at(3))
        _record_refund(_record(source, organization=None, amount=D("4.00")), "4.00", _at(3))  # no organization
    _record(PlatformFeeRecord.Source.OFFLINE_TICKET, organization=org, amount=D("8.00"))
    _record(organization=None, event=old_event, amount=D("16.00"))  # the event gives the organization

    assert _summary(org, _MARCH) == ({"EUR": D("16.00")}, 0, {})
    assert _report_online(org, _MARCH) == ({"EUR": D("16.00")}, {})
    # The whole platform: also the other organization, never the records without an organization.
    assert _recap(_MARCH) == (2, {"EUR": D("18.00")}, 1, {"EUR": D("2.00")})


def test_a_removed_payer_of_a_ticket_that_stays_counts_once(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event)
    payment = _payment(ticket, "103.07", user=holder)
    _refund(payment, "3.07", succeeded=_at(3))

    def check() -> None:
        money = {"EUR": D("103.07")}
        assert _summary(org, _MARCH) == (money, 1, {"EUR": D("3.07")})
        assert _recap(_MARCH) == (1, money, 0, {})
        assert _report_online(org, _MARCH) == (money, {"EUR": D("3.07")})

    check()
    _delete(holder)
    assert not Payment.objects.exists()
    assert Ticket.objects.filter(pk=ticket.pk).exists()
    check()


def test_a_record_without_a_sale_date_counts_at_its_payment_date_when_the_tier_becomes_online(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """The payer is gone and the ticket of the other person stays, so its tier decides, also after a change."""
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event, method=TicketTier.PaymentMethod.OFFLINE, price="107.09")
    payment = _payment(ticket, "107.09", user=holder)
    _delete(holder)
    record = PlatformFeeRecord.objects.get(pk=payment.pk)
    assert record.sold_at is None
    assert _summary(org, _MARCH) == ({}, 0, {})

    TicketTier.objects.filter(pk=ticket.tier_id).update(payment_method=TicketTier.PaymentMethod.ONLINE)

    money = {"EUR": D("107.09")}
    assert _summary(org, _MARCH) == (money, 0, {})
    assert _recap(_MARCH) == (1, money, 0, {})
    assert _report_online(org, _MARCH) == (money, {})


def test_the_window_of_records_includes_its_start_and_excludes_its_end(org: Organization) -> None:
    start, end = period_bounds(*_MARCH)
    inside = end - timedelta(microseconds=1)
    for when, amount in ((start, "1.00"), (inside, "2.00"), (end, "4.00"), (start - timedelta(microseconds=1), "8.00")):
        ticket = _record(organization=org, sold_at=when, amount=D(amount))
        _record_refund(ticket, amount, when)
        _record(PlatformFeeRecord.Source.MEMBERSHIP, organization=org, sold_at=when, amount=D(amount))

    assert _summary(org, _MARCH) == ({"EUR": D("3.00")}, 2, {"EUR": D("3.00")})
    assert _recap(_MARCH) == (2, {"EUR": D("3.00")}, 2, {"EUR": D("3.00")})


@pytest.mark.parametrize(
    ("totals", "live_table", "record_table"),
    [
        (collected_money.ticket_payment_totals, "events_payment", "events_platformfeerecord"),
        (collected_money.ticket_refund_totals, "events_refund", "events_salerecordrefund"),
        (collected_money.membership_payment_totals, "events_membershippayment", "events_platformfeerecord"),
    ],
)
def test_live_rows_and_records_are_read_in_one_statement(
    org: Organization,
    totals: t.Callable[[datetime, datetime, Organization], collected_money.PaymentTotals],
    live_table: str,
    record_table: str,
) -> None:
    """A deletion that commits between two statements could count a sale twice."""
    with CaptureQueriesContext(connection) as queries:
        totals(*period_bounds(*_MARCH), org)

    (query,) = queries.captured_queries
    assert f'FROM "{live_table}"' in query["sql"]
    assert f'FROM "{record_table}"' in query["sql"]
