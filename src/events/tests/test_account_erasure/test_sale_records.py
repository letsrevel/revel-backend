"""The revenue of an organizer does not change when a buyer deletes the account (#2099).

The main shape: build a sale, read every revenue view, delete the account, and compare the views.
"""

import typing as t
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from common.models import SiteSettings
from conftest import RevelUserFactory
from events.models import (
    Event,
    EventSeries,
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    Payment,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.service import revenue_aggregation
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event
from events.service.invoice_service import generate_invoices_for_period
from events.service.organization_service.lifecycle import delete_organization
from events.service.platform_fee_record_service import record_removed_sales
from events.service.platform_fee_sources import fee_sources, period_bounds, read_together
from events.service.revenue_aggregation import (
    ReportScope,
    build_revenue_report_data,
    compute_revenue_data_hash,
    event_financials,
    organization_financials,
)
from events.service.ticket_service import delete_tickets, unconfirm_ticket_payment
from events.service.ticket_tier_deletion_service import delete_ticket_tier

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]
Output = dict[str, t.Any]
Method = TicketTier.PaymentMethod
Status = Ticket.TicketStatus

_LONG_ENDED = timedelta(days=200)  # past the 120 days, so the deletion keeps nothing
_UPCOMING = -timedelta(days=5)
_YEAR = (date(2025, 1, 1), date(2025, 12, 31))
_MONTHS = [  # January to November
    (date(2025, month, 1), date(2025, month + 1, 1) - timedelta(days=1)) for month in range(1, 12)
]


@pytest.fixture(autouse=True)
def outside_services(settings: t.Any, tmp_path: t.Any) -> t.Iterator[None]:
    """Fake Stripe and PDF rendering; keep the files of the test in its own folder."""
    settings.MEDIA_ROOT = str(tmp_path)
    with (
        patch("common.service.invoice_utils.HTML") as html,
        patch("stripe.Subscription.cancel"),
        patch("stripe.checkout.Session.expire"),
    ):
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield


@pytest.fixture
def org(organization: Organization) -> Organization:
    """An Austrian organization with 20% VAT."""
    organization.vat_rate = Decimal("20.00")
    organization.vat_country_code = "AT"
    organization.save(update_fields=["vat_rate", "vat_country_code"])
    return organization


@pytest.fixture
def holder(revel_user_factory: RevelUserFactory) -> RevelUser:
    """The account that is deleted."""
    return revel_user_factory.create_user(
        username="buyer@example.com", email="buyer@example.com", first_name="Ada", last_name="Lovelace"
    )


@pytest.fixture
def old_event(org: Organization, ended_event_factory: Factory) -> Event:
    """An event that ended long enough ago for its tickets to go with the account."""
    return ended_event_factory(_LONG_ENDED)


def _at(month: int, day: int = 10) -> datetime:
    return timezone.make_aware(datetime(2025, month, day, 12, 0))


def _ticket(
    user: RevelUser,
    event: Event,
    *,
    method: str = Method.ONLINE,
    status: str = Status.ACTIVE,
    price: str = "10.00",
    sold: datetime | None = None,
    **updates: t.Any,
) -> Ticket:
    """A ticket on its own tier. ``updates`` are written past the model validation."""
    tier = TicketTier.objects.create(
        event=event, name=f"Tier {TicketTier.objects.count()}", price=Decimal(price), payment_method=method
    )
    ticket = Ticket.objects.create(event=event, tier=tier, user=user, status=status)
    Ticket.objects.filter(pk=ticket.pk).update(created_at=sold or _at(3), **updates)
    ticket.refresh_from_db()
    return ticket


def _payment(
    ticket: Ticket,
    amount: str,
    *,
    user: RevelUser | None = None,
    fee: str = "1.01",
    status: str = Payment.PaymentStatus.SUCCEEDED,
    sold: datetime | None = None,
    **values: t.Any,
) -> Payment:
    payment = Payment.objects.create(
        ticket=ticket,
        user=user or ticket.user,
        amount=Decimal(amount),
        platform_fee=Decimal(fee),
        currency="EUR",
        status=status,
        stripe_session_id=f"cs_{ticket.pk}",
        stripe_payment_intent_id=f"pi_{ticket.pk}",
    )
    Payment.objects.filter(pk=payment.pk).update(created_at=sold or ticket.created_at, **values)
    payment.refresh_from_db()
    return payment


def _online(user: RevelUser, event: Event, amount: str, **kwargs: t.Any) -> Payment:
    sold = kwargs.get("sold")
    return _payment(_ticket(user, event, sold=sold), amount, **kwargs)


def _refund(
    payment: Payment,
    amount: str,
    *,
    status: str = Refund.RefundStatus.SUCCEEDED,
    succeeded: datetime | None = None,
    updated: datetime | None = None,
    **values: t.Any,
) -> Refund:
    refund = Refund.objects.create(
        payment=payment,
        amount=Decimal(amount),
        currency="EUR",
        status=status,
        source=Refund.Source.ORGANIZER_API,
        **values,
    )
    Refund.objects.filter(pk=refund.pk).update(succeeded_at=succeeded, updated_at=updated or succeeded or _at(6))
    return refund


def _membership(
    user: RevelUser,
    org: Organization,
    amount: str,
    *,
    sold: datetime | None = None,
    **values: t.Any,
) -> MembershipPayment:
    tier = MembershipTier.objects.create(organization=org, name=f"Member {MembershipTier.objects.count()}")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name=f"Plan {tier.name}",
        price=Decimal("10"),
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    subscription = MembershipSubscription.objects.create(
        user=user, plan=plan, organization=org, status=MembershipSubscription.SubscriptionStatus.CANCELLED
    )
    payment = MembershipPayment.objects.create(
        subscription=subscription,
        amount=Decimal(amount),
        currency="EUR",
        status=values.pop("status", MembershipPayment.PaymentStatus.SUCCEEDED),
        period_start=_at(3),
        period_end=_at(4),
    )
    MembershipPayment.objects.filter(pk=payment.pk).update(created_at=sold or _at(3), **values)
    payment.refresh_from_db()
    return payment


def _output(org: Organization, events: t.Sequence[Event] = (), period: tuple[date, date] = _YEAR) -> Output:
    """Every revenue view of the period. Rows of one day have no defined order, so they are sorted."""
    org = Organization.objects.get(pk=org.pk)
    scope = ReportScope(org, None, *period)
    data = build_revenue_report_data(scope)
    report = replace(
        data,
        generated_at=_at(1),
        sections=[
            replace(section, transactions=sorted(section.transactions, key=lambda r: (r.date, r.payment_id)))
            for section in data.sections
        ],
        membership_payments=sorted(data.membership_payments, key=lambda r: (r.date, r.payment_id)),
    )
    return {
        "report": report,
        "organization": organization_financials(scope, currency=None, sort="revenue", order="desc"),
        "events": [event_financials(event, ReportScope(org, event.pk, *period)) for event in events],
    }


def _without_members(output: Output) -> Output:
    report = output["report"]
    rows = [replace(row, member_email="", member_name="") for row in report.membership_payments]
    return {**output, "report": replace(report, membership_payments=rows)}


def _ticket_totals(output: Output) -> tuple[t.Any, ...]:
    """Gross, refunds and number of tickets sold, in EUR."""
    totals = output["organization"].totals
    if not totals:
        return Decimal("0"), Decimal("0"), 0
    (eur,) = totals
    return eur.gross, eur.refunds, eur.sold_count


def _rows(output: Output) -> list[t.Any]:
    return [row for section in output["report"].sections for row in section.transactions]


def _record_ids() -> set[t.Any]:
    return set(PlatformFeeRecord.objects.values_list("pk", flat=True))


def _delete(user: RevelUser, **kwargs: t.Any) -> None:
    delete_user_account(str(user.pk), **kwargs)


def _assert_rows_gone() -> None:
    assert not Payment.objects.exists()
    assert not Ticket.objects.exists()
    assert not MembershipPayment.objects.exists()


# ---- one removed sale of each kind ----


class Sale(t.NamedTuple):
    """What a builder made: the id of the expected record and the expected ticket totals of the year."""

    record_id: t.Any
    gross: str
    refunds: str = "0.00"


def _stored_vat(user: RevelUser, event: Event) -> Sale:
    vat = {"net_amount": Decimal("32.86"), "vat_amount": Decimal("4.27"), "vat_rate": Decimal("13.00")}
    return Sale(_online(user, event, "37.13", **vat).pk, "37.13")


def _org_rate(user: RevelUser, event: Event) -> Sale:
    return Sale(_online(user, event, "41.17").pk, "41.17")


def _reverse_charge(user: RevelUser, event: Event) -> Sale:
    payment = _online(
        user,
        event,
        "43.19",
        net_amount=Decimal("43.19"),
        vat_amount=Decimal("0.00"),
        vat_rate=Decimal("0.00"),
        buyer_billing_snapshot={"reverse_charge": True, "vat_country_code": "DE"},
    )
    return Sale(payment.pk, "43.19")


def _zero_fee(user: RevelUser, event: Event) -> Sale:
    return Sale(_online(user, event, "47.23", fee="0.00").pk, "47.23")


def _numbered(user: RevelUser, event: Event) -> Sale:
    ticket = _ticket(user, event, discount_amount=Decimal("3.33"), ticket_series="ORG", ticket_number=42)
    return Sale(_payment(ticket, "53.29").pk, "53.29")


def _offline_active(user: RevelUser, event: Event) -> Sale:
    return Sale(_ticket(user, event, method=Method.OFFLINE, price="59.31").pk, "59.31")


def _door_checked_in(user: RevelUser, event: Event) -> Sale:
    ticket = _ticket(user, event, method=Method.AT_THE_DOOR, status=Status.CHECKED_IN, price="61.37")
    return Sale(ticket.pk, "61.37")


def _offline_part_refund(user: RevelUser, event: Event) -> Sale:
    ticket = _ticket(
        user,
        event,
        method=Method.OFFLINE,
        status=Status.CANCELLED,
        price="67.41",
        offline_refund_amount=Decimal("4.03"),
        cancelled_at=_at(5),
    )
    return Sale(ticket.pk, "67.41", "4.03")


def _offline_money_kept(user: RevelUser, event: Event) -> Sale:
    ticket = _ticket(
        user,
        event,
        method=Method.OFFLINE,
        status=Status.CANCELLED,
        price="71.43",
        offline_refund_amount=Decimal("0.00"),
        cancelled_at=_at(5),
    )
    return Sale(ticket.pk, "71.43")


@pytest.mark.parametrize(
    "build",
    [
        _stored_vat,
        _org_rate,
        _reverse_charge,
        _zero_fee,
        _numbered,
        _offline_active,
        _door_checked_in,
        _offline_part_refund,
        _offline_money_kept,
    ],
)
@pytest.mark.parametrize("force", [False, True], ids=["delete", "force_delete"])
def test_a_removed_ticket_sale_stays_in_every_revenue_view(
    org: Organization,
    holder: RevelUser,
    old_event: Event,
    build: t.Callable[[RevelUser, Event], Sale],
    force: bool,
) -> None:
    sale = build(holder, old_event)
    before = _output(org, [old_event])
    may = _output(org, [old_event], _MONTHS[4])
    assert _ticket_totals(before) == (Decimal(sale.gross), Decimal(sale.refunds), 1)

    _delete(holder, force_full_delete=force)

    _assert_rows_gone()
    assert _record_ids() == {sale.record_id}
    assert _output(org, [old_event]) == before
    assert _output(org, [old_event], _MONTHS[4]) == may


def test_the_record_keeps_the_tax_the_country_and_the_ticket_number(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    reverse = _reverse_charge(holder, old_event)
    numbered = _numbered(holder, old_event)

    _delete(holder)

    rows = {row.payment_id: row for row in _rows(_output(org))}
    rc = rows[str(reverse.record_id)]
    assert (rc.reverse_charge, rc.buyer_country, rc.net, rc.vat_amount) == (True, "DE", Decimal("43.19"), 0)
    other = rows[str(numbered.record_id)]
    assert (other.ticket_number, other.discount) == ("ORG-000042", Decimal("3.33"))


def test_a_door_ticket_without_check_in_is_no_sale_and_gets_no_record(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    _ticket(holder, old_event, method=Method.AT_THE_DOOR, price="73.47")
    _ticket(holder, old_event, method=Method.OFFLINE, status=Status.PENDING, price="79.49")
    assert _ticket_totals(_output(org)) == (0, 0, 0)

    _delete(holder)

    _assert_rows_gone()
    assert not PlatformFeeRecord.objects.exists()
    assert _ticket_totals(_output(org)) == (0, 0, 0)


@pytest.mark.parametrize("status", [Payment.PaymentStatus.PENDING, Payment.PaymentStatus.FAILED])
def test_an_unpaid_payment_gets_no_record(holder: RevelUser, old_event: Event, status: str) -> None:
    _online(holder, old_event, "83.53", status=status)
    _membership(holder, old_event.organization, "89.57", status=status)

    _delete(holder)

    _assert_rows_gone()
    assert not PlatformFeeRecord.objects.exists()


def test_each_refund_stays_in_its_own_month(org: Organization, holder: RevelUser, old_event: Event) -> None:
    ticket = _ticket(holder, old_event, status=Status.CANCELLED, sold=_at(1))
    payment = _payment(ticket, "97.31")
    _refund(payment, "11.11", succeeded=_at(2))
    _refund(payment, "7.07", updated=_at(3))  # SUCCEEDED, from before succeeded_at existed
    _refund(payment, "13.17", succeeded=_at(4))
    _refund(payment, "17.19", status=Refund.RefundStatus.PENDING, updated=_at(5))
    _refund(payment, "19.23", status=Refund.RefundStatus.FAILED, updated=_at(6))
    before = {month: _output(org, [old_event], period) for month, period in enumerate(_MONTHS, start=1)}
    year = _output(org, [old_event])
    assert [_ticket_totals(before[month])[1] for month in range(1, 7)] == [
        0,
        Decimal("11.11"),
        Decimal("7.07"),
        Decimal("13.17"),
        0,
        0,
    ]

    _delete(holder)

    _assert_rows_gone()
    assert SaleRecordRefund.objects.count() == 5
    assert _output(org, [old_event]) == year
    for month, period in enumerate(_MONTHS, start=1):
        assert _output(org, [old_event], period) == before[month], month


@pytest.mark.parametrize(
    ("values", "refunded"),
    [
        ({}, "0.00"),
        ({"refund_amount": Decimal("5.25"), "refunded_at": _at(5)}, "5.25"),
        (
            {"refund_amount": Decimal("101.03"), "refunded_at": _at(5), "status": "refunded"},
            "101.03",
        ),
    ],
    ids=["paid", "part_refund", "full_refund"],
)
@pytest.mark.parametrize("manual", [False, True], ids=["online", "manual_other_month"])
def test_a_removed_membership_payment_stays_in_every_revenue_view(
    org: Organization, holder: RevelUser, values: dict[str, t.Any], refunded: str, manual: bool
) -> None:
    extra = {"occurred_at": _at(1)} if manual else {}
    payment = _membership(holder, org, "101.03", platform_fee=Decimal("2.29"), **values, **extra)
    periods = [_YEAR, _MONTHS[0], _MONTHS[2], _MONTHS[4]]
    before = [_output(org, period=period) for period in periods]
    (year,) = before[0]["report"].memberships
    assert (year.gross, year.refunded_amount, year.payment_count) == (Decimal("101.03"), Decimal(refunded), 1)
    assert before[0]["report"].membership_payments[0].member_email == holder.email
    assert bool(before[1]["report"].memberships) is manual  # January

    _delete(holder)

    _assert_rows_gone()
    assert _record_ids() == {payment.pk}
    after = [_output(org, period=period) for period in periods]
    assert after == [_without_members(output) for output in before]
    (row,) = after[0]["report"].membership_payments
    assert (row.member_email, row.member_name) == ("", "")


def test_a_payment_for_another_persons_ticket_goes_and_the_sale_stays(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event)
    payment = _payment(ticket, "103.07", user=holder)
    before = _output(org, [old_event])
    assert _ticket_totals(before) == (Decimal("103.07"), 0, 1)

    _delete(holder)

    assert not Payment.objects.exists()
    assert Ticket.objects.filter(pk=ticket.pk).exists()
    assert _record_ids() == {payment.pk}
    assert _output(org, [old_event]) == before


def test_an_online_payment_of_an_offline_tier_is_counted_once(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    """A pass that was paid online gives a ticket on an offline tier."""
    ticket = _ticket(holder, old_event, method=Method.OFFLINE, price="107.09")
    payment = _payment(ticket, "107.09")
    before = _output(org, [old_event])
    assert _ticket_totals(before) == (Decimal("107.09"), 0, 1)

    _delete(holder)

    _assert_rows_gone()
    assert PlatformFeeRecord.objects.get(pk=payment.pk).sold_at is None
    assert PlatformFeeRecord.objects.get(pk=ticket.pk).sold_at is not None
    assert _output(org, [old_event]) == before


def _set_method(ticket: Ticket, method: str) -> None:
    """The organizer changes the payment method of a tier that has sold tickets."""
    TicketTier.objects.filter(pk=ticket.tier_id).update(payment_method=method)


@pytest.mark.parametrize(
    ("at_deletion", "later", "sold_count"),
    [
        (Method.ONLINE, Method.OFFLINE, 1),
        (Method.OFFLINE, Method.ONLINE, 1),
        (Method.ONLINE, Method.AT_THE_DOOR, 0),  # the holder did not check in: a live sale is not counted either
        (Method.AT_THE_DOOR, Method.ONLINE, 1),
    ],
)
def test_a_paid_ticket_of_another_person_follows_a_new_payment_method_as_a_live_sale(
    org: Organization,
    holder: RevelUser,
    old_event: Event,
    revel_user_factory: RevelUserFactory,
    at_deletion: str,
    later: str,
    sold_count: int,
) -> None:
    """The payer deletes the account, the tier changes, and then the holder deletes the account too."""
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event, method=later, price="103.07")
    _payment(ticket, "103.07", user=holder)
    live = _output(org, [old_event])
    assert _ticket_totals(live)[2] == sold_count
    _set_method(ticket, at_deletion)

    _delete(holder)
    _set_method(ticket, later)

    assert _output(org, [old_event]) == live

    _delete(other)

    _assert_rows_gone()
    assert _output(org, [old_event]) == live
    _set_method(ticket, at_deletion)
    assert _output(org, [old_event]) == live


@pytest.mark.parametrize(
    ("at_deletion", "later"), [(Method.OFFLINE, Method.ONLINE), (Method.ONLINE, Method.OFFLINE), (Method.ONLINE,) * 2]
)
def test_an_admin_delete_of_the_ticket_leaves_the_record_as_the_tier_was(
    org: Organization,
    holder: RevelUser,
    old_event: Event,
    revel_user_factory: RevelUserFactory,
    at_deletion: str,
    later: str,
) -> None:
    """The record is a sale on an ONLINE tier. On an OFFLINE tier the ticket was the sale, and it is deleted."""
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event, method=at_deletion, price="103.07")
    _payment(ticket, "103.07", user=holder)
    _delete(holder)
    _set_method(ticket, later)
    assert _ticket_totals(_output(org)) == (Decimal("103.07"), 0, 1)

    delete_tickets(Ticket.objects.filter(pk=ticket.pk))

    expected = (Decimal("103.07"), 0, 1) if later == Method.ONLINE else (Decimal("0"), Decimal("0"), 0)
    assert _ticket_totals(_output(org)) == expected


@pytest.mark.parametrize("deleted", ["tier", "event", "series", "organization"])
@pytest.mark.parametrize(("at_deletion", "later"), [(Method.ONLINE, Method.OFFLINE), (Method.OFFLINE, Method.ONLINE)])
def test_a_delete_with_a_pending_ticket_leaves_the_record_as_the_tier_was(
    org: Organization,
    holder: RevelUser,
    old_event: Event,
    revel_user_factory: RevelUserFactory,
    at_deletion: str,
    later: str,
    deleted: str,
) -> None:
    """Staff undo the confirmation of a ticket whose payer is gone. A PENDING ticket does not block these deletes."""
    series = EventSeries.objects.create(organization=org, name="Deleted later", slug="deleted-later")
    Event.objects.filter(pk=old_event.pk).update(event_series=series)
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event, method=at_deletion, price="103.07")
    _payment(ticket, "103.07", user=holder)
    _delete(holder)
    _set_method(ticket, Method.OFFLINE)  # only an offline ticket can be unconfirmed
    unconfirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=ticket.pk))
    _set_method(ticket, later)
    before = _ticket_totals(_output(org))
    assert before == ((Decimal("103.07"), 0, 1) if later == Method.ONLINE else (0, 0, 0))

    deletes: dict[str, t.Callable[[], None]] = {
        "tier": lambda: delete_ticket_tier(TicketTier.objects.get(pk=ticket.tier_id)),
        "event": lambda: delete_event(Event.objects.get(pk=old_event.pk)),
        "series": lambda: delete_event_series(series),
        "organization": lambda: delete_organization(org),
    }
    deletes[deleted]()

    assert not Ticket.objects.exists()
    assert (PlatformFeeRecord.objects.get().sold_at is not None) == (later == Method.ONLINE)
    if deleted != "organization":  # it has no revenue page any more
        assert _ticket_totals(_output(org)) == before


def test_the_deletion_of_the_holder_changes_the_data_hash_when_it_changes_the_record(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = revel_user_factory.create_user(username="other@example.com", email="other@example.com")
    ticket = _ticket(other, old_event, method=Method.OFFLINE, price="103.07")
    payment = _payment(ticket, "103.07", user=holder)
    _delete(holder)
    _set_method(ticket, Method.ONLINE)
    record = PlatformFeeRecord.objects.get(pk=payment.pk)
    assert record.sold_at is None

    _delete(other)

    changed = PlatformFeeRecord.objects.get(pk=payment.pk)
    assert changed.sold_at == changed.paid_at
    assert changed.updated_at > record.updated_at


def test_a_kept_ticket_stays_live_and_counts_once(
    org: Organization, holder: RevelUser, ended_event_factory: Factory
) -> None:
    event = ended_event_factory(_UPCOMING)
    kept = _online(holder, event, "109.13")
    removed = _payment(_ticket(holder, event, status=Status.CANCELLED), "113.17")
    before = _output(org, [event])
    assert _ticket_totals(before) == (Decimal("222.30"), 0, 2)

    _delete(holder)

    assert list(Payment.objects.values_list("pk", flat=True)) == [kept.pk]
    assert _record_ids() == {removed.pk}
    assert _output(org, [event]) == before


def test_a_sale_in_live_rows_and_records_is_counted_once(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    """A deletion that commits between the two reads leaves a sale in both."""
    _org_rate(holder, old_event)
    _offline_active(holder, old_event)
    _membership(holder, org, "127.19")
    before = _output(org, [old_event])

    with transaction.atomic():
        assert record_removed_sales(holder, None) == 3

    assert Payment.objects.count() == 1
    assert PlatformFeeRecord.objects.count() == 3
    assert _without_members(_output(org, [old_event])) == _without_members(before)


def test_a_kept_offline_ticket_gets_no_record_and_its_later_refund_counts(
    org: Organization, holder: RevelUser, ended_event_factory: Factory
) -> None:
    event = ended_event_factory(_UPCOMING)
    kept = _ticket(holder, event, method=Method.OFFLINE, price="117.21")
    removed = _payment(_ticket(holder, event, status=Status.CANCELLED), "113.17")
    before = _output(org, [event])

    _delete(holder)

    assert _record_ids() == {removed.pk}
    assert _output(org, [event]) == before
    Ticket.objects.filter(pk=kept.pk).update(
        status=Status.CANCELLED, offline_refund_amount=Decimal("5.05"), cancelled_at=_at(5)
    )
    assert _ticket_totals(_output(org)) == (Decimal("230.38"), Decimal("5.05"), 2)


@pytest.mark.parametrize(
    "readers", [("_offline_tickets", "_ticket_records"), ("_membership_payments", "_membership_records")]
)
def test_a_deletion_between_the_two_reads_loses_no_sale(
    org: Organization, holder: RevelUser, old_event: Event, readers: tuple[str, str]
) -> None:
    """The deletion commits right after the first of the two reads, whichever that is."""
    _org_rate(holder, old_event)
    _offline_active(holder, old_event)
    _membership(holder, org, "127.19")
    before = _output(org)

    def then_delete(read: t.Callable[[ReportScope], t.Iterable[t.Any]]) -> t.Callable[[ReportScope], list[t.Any]]:
        def wrapped(scope: ReportScope) -> list[t.Any]:
            rows = list(read(scope))
            if RevelUser.objects.filter(pk=holder.pk).exists():
                _delete(holder)
            return rows

        return wrapped

    patched: dict[str, t.Any] = {name: then_delete(getattr(revenue_aggregation, name)) for name in readers}
    with patch.multiple(revenue_aggregation, **patched):
        during = organization_financials(ReportScope(org, None, *_YEAR), currency=None, sort="revenue", order="desc")

    _assert_rows_gone()
    assert during == before["organization"]


def test_another_organization_sees_no_record(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = Organization.objects.create(
        name="Other", slug="other-org", owner=revel_user_factory.create_user(username="o@example.com")
    )
    _org_rate(holder, old_event)
    _offline_active(holder, old_event)
    _membership(holder, org, "127.19")
    scope = ReportScope(other, None, *_YEAR)
    empty_hash = compute_revenue_data_hash(scope)

    _delete(holder)

    assert PlatformFeeRecord.objects.filter(organization=org).count() == 3
    for event_is_deleted in (False, True):
        if event_is_deleted:
            delete_event(old_event)
        output = _output(other)
        assert (output["report"].sections, output["report"].membership_payments) == ([], [])
        assert (output["organization"].totals, output["organization"].memberships) == ([], [])
        assert compute_revenue_data_hash(scope) == empty_hash


def test_the_report_of_one_event_holds_only_its_own_records(
    org: Organization, holder: RevelUser, old_event: Event, ended_event_factory: Factory
) -> None:
    own = _org_rate(holder, old_event)
    _offline_active(holder, ended_event_factory(timedelta(days=300)))
    _membership(holder, org, "127.19")

    _delete(holder)

    report = build_revenue_report_data(ReportScope(org, old_event.pk, *_YEAR))
    assert [row.payment_id for section in report.sections for row in section.transactions] == [str(own.record_id)]
    assert (report.memberships, report.membership_payments) == ([], [])


def test_an_old_record_with_only_fee_fields_is_in_no_revenue_view(org: Organization, old_event: Event) -> None:
    for source in (PlatformFeeRecord.Source.TICKET, PlatformFeeRecord.Source.MEMBERSHIP):
        PlatformFeeRecord.objects.create(
            organization=org,
            event=old_event,
            source=source,
            status=PlatformFeeRecord.Status.SUCCEEDED,
            paid_at=_at(3),
            amount=Decimal("131.23"),
            platform_fee=Decimal("2.02"),
            currency="EUR",
        )

    output = _output(org, [old_event])

    assert output["report"].sections == []
    assert output["report"].memberships == []
    assert output["report"].membership_payments == []
    assert output["organization"].totals == []
    assert output["events"][0].by_currency == []


def test_a_new_org_vat_rate_does_not_change_the_tax_of_a_removed_sale(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    _org_rate(holder, old_event)
    _offline_part_refund(holder, old_event)
    before = _output(org, [old_event])
    _delete(holder)

    Organization.objects.filter(pk=org.pk).update(vat_rate=Decimal("7.00"))

    after = _output(org, [old_event])
    assert after["report"].sections == before["report"].sections
    assert after["organization"] == before["organization"]
    assert after["events"] == before["events"]


@pytest.mark.parametrize("dangling", [False, True])
def test_the_sales_of_a_deleted_event_stay_in_the_organization_totals_and_the_report(
    org: Organization, holder: RevelUser, old_event: Event, ended_event_factory: Factory, dangling: bool
) -> None:
    """The organizer can delete an event when all its buyers deleted their accounts.

    The previous release does not know the link to the event, so its delete leaves the old id (``dangling``).
    """
    other_event = ended_event_factory(timedelta(days=300))
    _org_rate(holder, old_event)
    _offline_part_refund(holder, old_event)
    _offline_active(holder, other_event)
    before = _output(org, [other_event])
    _delete(holder)

    delete_event(Event.objects.get(pk=old_event.pk))

    assert not Event.objects.filter(pk=old_event.pk).exists()
    if dangling:
        PlatformFeeRecord.objects.filter(event=None).update(event_id=old_event.pk)
    after = _output(org, [other_event])
    assert after["report"] == before["report"]
    assert after["events"] == before["events"]
    assert after["organization"].totals == before["organization"].totals
    assert after["organization"].combined_totals == before["organization"].combined_totals
    assert {event.event_id for event in before["organization"].events} == {old_event.pk, other_event.pk}
    assert [event.event_id for event in after["organization"].events] == [other_event.pk]


def test_a_record_follows_an_event_that_moves_to_another_organization(
    org: Organization, holder: RevelUser, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    other = Organization.objects.create(
        name="Other", slug="other-org", owner=revel_user_factory.create_user(username="o@example.com")
    )
    sale = _org_rate(holder, old_event)
    _delete(holder)

    Event.objects.filter(pk=old_event.pk).update(organization=other)

    assert _rows(_output(org)) == []
    assert [row.payment_id for row in _rows(_output(other))] == [str(sale.record_id)]


def test_a_deleted_tier_keeps_its_name_in_the_report(org: Organization, holder: RevelUser, old_event: Event) -> None:
    sale = _org_rate(holder, old_event)
    tier = Ticket.objects.get().tier
    before = _output(org, [old_event])
    _delete(holder)

    TicketTier.objects.get(pk=tier.pk).delete()

    assert PlatformFeeRecord.objects.get(pk=sale.record_id).tier_id is None
    assert [row.tier for row in _rows(_output(org))] == [tier.name]
    assert _output(org, [old_event]) == before


def test_the_data_hash_changes_at_the_deletion_and_is_then_stable(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    _org_rate(holder, old_event)
    scope = ReportScope(org, None, *_YEAR)
    before = compute_revenue_data_hash(scope)
    assert compute_revenue_data_hash(scope) == before

    _delete(holder)

    after = compute_revenue_data_hash(scope)
    assert after != before
    assert compute_revenue_data_hash(scope) == after
    # The record is part of the hash: a later change to it (a late refund) makes a new report.
    PlatformFeeRecord.objects.update(updated_at=timezone.now() + timedelta(seconds=5))
    assert compute_revenue_data_hash(scope) != after


def test_a_change_of_a_membership_record_changes_the_data_hash(org: Organization, holder: RevelUser) -> None:
    _membership(holder, org, "127.19")
    _delete(holder)
    scope = ReportScope(org, None, *_YEAR)
    before = compute_revenue_data_hash(scope)

    PlatformFeeRecord.objects.update(updated_at=timezone.now() + timedelta(seconds=5))

    assert compute_revenue_data_hash(scope) != before


def test_an_offline_record_changes_no_platform_fee_total(
    org: Organization, holder: RevelUser, old_event: Event
) -> None:
    site = SiteSettings.get_solo()
    site.platform_business_name = "Revel Platform"
    site.platform_business_address = "Via Roma 1, Roma"
    site.platform_vat_id = "IT12345678901"
    site.platform_vat_country = "IT"
    site.platform_vat_rate = Decimal("22.00")
    site.save()
    _online(holder, old_event, "137.29", fee="4.07", sold=_at(3))
    _offline_active(holder, old_event)
    march = (date(2025, 3, 1), date(2025, 3, 31))

    def fee_rows() -> list[tuple[t.Any, ...]]:
        columns = ("fee_org_id", "fee_at", "is_ticket", "amount", "platform_fee")
        queries = [query.values_list(*columns) for query in fee_sources(*period_bounds(*march))]
        return sorted(read_together(queries), key=str)

    rows = fee_rows()
    assert len(rows) == 1

    _delete(holder)

    assert PlatformFeeRecord.objects.filter(source=PlatformFeeRecord.Source.OFFLINE_TICKET).count() == 1
    assert fee_rows() == rows
    (invoice,) = generate_invoices_for_period(*march)
    assert (invoice.fee_gross, invoice.total_tickets, invoice.total_ticket_revenue) == (
        Decimal("4.07"),
        1,
        Decimal("137.29"),
    )


def test_no_record_holds_personal_data(
    org: Organization, old_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    user = revel_user_factory.create_user(
        username="zzmark-username@example.com",
        email="zzmark-username@example.com",
        first_name="Zzmarkfirst",
        last_name="Zzmarklast",
        preferred_name="Zzmarkpreferred",
        phone_number="+436609876543",
    )
    staff = revel_user_factory.create_user(
        username="zzmark-staff@example.com", email="zzmark-staff@example.com", first_name="Zzmarkstaff"
    )
    person: dict[str, t.Any] = {
        "guest_name": "zzmark guest",
        "holder_email": "zzmark-holder@example.com",
    }
    cancelled: dict[str, t.Any] = {**person, "cancellation_reason": "zzmark cancel", "cancelled_by": staff}
    snapshot = {
        "billing_name": "zzmark billing",
        "billing_address": "zzmark street",
        "billing_email": "zzmark-bill@example.com",
        "vat_id": "zzmarkvat",
        "vat_country_code": "DE",
    }
    online = _payment(
        _ticket(user, old_event, **person),
        "139.31",
        buyer_billing_snapshot=snapshot,
        raw_response={"customer_details": {"name": "zzmark raw"}},
        refund_failure_reason="zzmark failure",
    )
    _refund(
        online,
        "3.07",
        succeeded=_at(4),
        reason="zzmark reason",
        failure_reason="zzmark failure",
        initiated_by=staff,
    )
    _ticket(
        user,
        old_event,
        method=Method.OFFLINE,
        status=Status.CANCELLED,
        price="149.37",
        offline_refund_amount=Decimal("2.02"),
        cancelled_at=_at(5),
        **cancelled,
    )
    _ticket(user, old_event, method=Method.AT_THE_DOOR, status=Status.CHECKED_IN, price="151.39", **person)
    _membership(
        user,
        org,
        "157.41",
        notes="zzmark notes",
        raw_response={"customer_email": "zzmark-invoice@example.com"},
        recorded_by=user,
    )
    markers = ("zzmark", "436609876543", str(user.pk), user.pk.hex, str(staff.pk), staff.pk.hex)

    _delete(user)

    _assert_rows_gone()
    assert PlatformFeeRecord.objects.count() == 4
    assert SaleRecordRefund.objects.count() == 1
    rows: list[t.Any] = [*PlatformFeeRecord.objects.all(), *SaleRecordRefund.objects.all()]
    for row in rows:
        for field in row._meta.concrete_fields:
            value = str(getattr(row, field.attname)).lower()
            assert not [marker for marker in markers if marker in value], f"{field.name} holds {value!r}"
