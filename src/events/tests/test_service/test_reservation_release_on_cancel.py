"""Cancelling an event releases its unpaid reservations, with or without refunds."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.test import TestCase
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    DiscountCode,
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    RecurrenceRule,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.tests.payment_step_helpers import (
    FakeStripe,
    cancel_event,
    client_for,
    fake_stripe,
    make_event,
    make_person,
    make_series_pass,
    make_stripe_ready,
    make_tier,
    pass_session_step,
    pay,
    post_json,
    reserve,
    reserve_pass,
    resume,
    run_held_back,
    session_step,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def stripe_api() -> t.Iterator[FakeStripe]:
    with fake_stripe() as fake:
        yield fake


@pytest.fixture
def org(organization: Organization) -> Organization:
    make_stripe_ready(organization)
    return organization


@pytest.fixture
def event(org: Organization) -> Event:
    return make_event(org)


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return make_tier(event)


@pytest.fixture
def buyer() -> RevelUser:
    return make_person("ada")


def _sold(tier: TicketTier) -> int:
    return TicketTier.objects.get(pk=tier.pk).quantity_sold


def _reserved(buyer: RevelUser, tier: TicketTier, **extra: t.Any) -> str:
    response = reserve(buyer, tier, **extra)
    assert response.status_code == 200, response.content
    assert Ticket.objects.get(user=buyer, event_id=tier.event_id).status == Ticket.TicketStatus.PENDING
    return t.cast(str, response.json()["reservation_id"])


def _open_session(buyer: RevelUser, reservation_id: str) -> str:
    response = session_step(buyer, reservation_id)
    assert response.status_code == 200, response.content
    return Payment.objects.filter(reservation_id=reservation_id).values_list("stripe_session_id", flat=True)[0]


def _cancel(event: Event, **kwargs: t.Any) -> list[t.Callable[[], t.Any]]:
    response, callbacks = cancel_event(event, **kwargs)
    assert response.status_code == 200, response.content
    return callbacks


def _assert_released(buyer: RevelUser, event: Event) -> None:
    assert Ticket.objects.get(user=buyer, event=event).status == Ticket.TicketStatus.CANCELLED


@pytest.mark.parametrize("with_code", [False, True], ids=["full-price", "discount-code"])
def test_cancel_releases_an_online_reservation(
    stripe_api: FakeStripe, org: Organization, event: Event, tier: TicketTier, buyer: RevelUser, with_code: bool
) -> None:
    code = DiscountCode.objects.create(
        organization=org,
        code="SPRING",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )
    sold_before = _sold(tier)
    reservation_id = _reserved(buyer, tier, **({"discount_code": code.code} if with_code else {}))
    assert _sold(tier) == sold_before + 1
    code.refresh_from_db()
    assert code.times_used == int(with_code)

    _cancel(event)

    _assert_released(buyer, event)
    assert Payment.objects.get(reservation_id=reservation_id).status == Payment.PaymentStatus.FAILED
    assert _sold(tier) == sold_before
    code.refresh_from_db()
    assert code.times_used == 0
    assert session_step(buyer, reservation_id).status_code == 404
    stripe_api.create.assert_not_called()


def test_payment_after_cancel_of_an_open_session_is_refunded_in_full(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    session_id = _open_session(buyer, _reserved(buyer, tier))

    _cancel(event)

    assert stripe_api.expired_session_ids() == [session_id]
    assert pay(session_id, 1000).status_code == 200
    _assert_released(buyer, event)
    stripe_api.refund.assert_called_once()
    assert stripe_api.refund.call_args.kwargs["amount"] == 1000


def test_payment_that_arrives_before_the_release_work_runs_is_refunded(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    sold_before = _sold(tier)
    session_id = _open_session(buyer, _reserved(buyer, tier))
    held_back = _cancel(event, run_on_commit=False)

    assert pay(session_id, 1000).status_code == 200

    _assert_released(buyer, event)
    assert _sold(tier) == sold_before
    stripe_api.refund.assert_called_once()
    assert stripe_api.refund.call_args.kwargs["amount"] == 1000

    run_held_back(held_back)

    assert _sold(tier) == sold_before
    stripe_api.refund.assert_called_once()


def test_session_step_of_a_cancelled_event_gives_no_link_before_the_release_work_runs(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    reservation_id = _reserved(buyer, tier)
    _cancel(event, run_on_commit=False)

    response = session_step(buyer, reservation_id)

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()
    stripe_api.create.assert_not_called()


@pytest.mark.parametrize("sessioned", [False, True], ids=["before-session-step", "open-session"])
def test_resume_of_a_cancelled_event_gives_no_link_before_the_release_work_runs(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser, sessioned: bool
) -> None:
    reservation_id = _reserved(buyer, tier)
    if sessioned:
        _open_session(buyer, reservation_id)
    payment = Payment.objects.get(reservation_id=reservation_id)
    _cancel(event, run_on_commit=False)
    created_before = stripe_api.create.call_count

    response = resume(buyer, payment.pk)

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()
    assert stripe_api.create.call_count == created_before


def test_cancel_leaves_a_paid_ticket_alone(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    payer = make_person("bea")
    paid_session = _open_session(payer, _reserved(payer, tier))
    assert pay(paid_session, 1000).status_code == 200
    assert Ticket.objects.get(user=payer).status == Ticket.TicketStatus.ACTIVE
    _reserved(buyer, tier)
    assert _sold(tier) == 2

    _cancel(event)

    _assert_released(buyer, event)
    assert Ticket.objects.get(user=payer).status == Ticket.TicketStatus.ACTIVE
    assert Payment.objects.get(user=payer).status == Payment.PaymentStatus.SUCCEEDED
    assert _sold(tier) == 1
    stripe_api.refund.assert_not_called()


def test_cancel_releases_a_pending_offline_ticket(event: Event, buyer: RevelUser) -> None:
    tier = make_tier(event, TicketTier.PaymentMethod.OFFLINE)
    assert reserve(buyer, tier).status_code == 200
    assert Ticket.objects.get(user=buyer).status == Ticket.TicketStatus.PENDING
    assert _sold(tier) == 1

    _cancel(event)

    _assert_released(buyer, event)
    assert _sold(tier) == 0


def test_cancel_with_refunds_expires_an_open_session(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    session_id = _open_session(buyer, _reserved(buyer, tier))

    _cancel(event, refund_tickets=True)

    _assert_released(buyer, event)
    assert stripe_api.expired_session_ids() == [session_id]


def test_cancelling_a_series_occurrence_releases_the_pending_ticket(
    stripe_api: FakeStripe, org: Organization, buyer: RevelUser
) -> None:
    start = (timezone.now() + timedelta(days=7)).replace(microsecond=0)
    rule = RecurrenceRule.objects.create(frequency=RecurrenceRule.Frequency.DAILY, interval=1, dtstart=start)
    series = EventSeries.objects.create(organization=org, name="Daily", slug="daily", recurrence_rule=rule)
    occurrence = make_event(org, event_series=series, start=start, end=start + timedelta(hours=2))
    tier = make_tier(occurrence)
    reservation_id = _reserved(buyer, tier)

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = post_json(
            client_for(org.owner),
            "cancel_series_occurrence",
            {"occurrence_date": start.isoformat()},
            slug=org.slug,
            series_id=series.pk,
        )

    assert response.status_code == 200, response.content
    assert Event.objects.get(pk=occurrence.pk).status == Event.EventStatus.CANCELLED
    _assert_released(buyer, occurrence)
    assert Payment.objects.get(reservation_id=reservation_id).status == Payment.PaymentStatus.FAILED
    assert _sold(tier) == 0


def _reserved_pass(buyer: RevelUser, series_pass: SeriesPass) -> str:
    response = reserve_pass(buyer, series_pass)
    assert response.status_code == 200, response.content
    assert Payment.objects.filter(user=buyer, status=Payment.PaymentStatus.PENDING).count() == 3
    return t.cast(str, response.json()["reservation_id"])


def test_series_pass_with_one_cancelled_event_charges_and_activates_the_rest(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series)
    reservation_id = _reserved_pass(buyer, series_pass)

    _cancel(events[0])

    _assert_released(buyer, events[0])
    live = Payment.objects.filter(reservation_id=reservation_id, status=Payment.PaymentStatus.PENDING)
    live_minor_units = int(sum(p.amount for p in live) * 100)
    assert live_minor_units == 2000
    response = pass_session_step(buyer, reservation_id)
    assert response.status_code == 200, response.content
    assert stripe_api.charged_minor_units() == live_minor_units
    session_id = live.values_list("stripe_session_id", flat=True)[0]
    assert pay(session_id, live_minor_units).status_code == 200
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    statuses = [Ticket.objects.get(user=buyer, event=e).status for e in events]
    assert statuses == [Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.ACTIVE]


def test_series_pass_with_every_event_cancelled_is_cancelled(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series)
    _reserved_pass(buyer, series_pass)
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 1

    for covered in events:
        _cancel(covered)

    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 0
    assert not HeldSeriesPass.objects.filter(user=buyer, status=HeldSeriesPass.HeldSeriesPassStatus.PENDING).exists()
