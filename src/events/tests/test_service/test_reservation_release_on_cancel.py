"""Cancelling an event releases its unpaid reservations, with or without refunds."""

import itertools
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from structlog.testing import capture_logs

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
    SeriesPassTierLink,
    Ticket,
    TicketTier,
)
from events.models.ticket import CancellationSource
from events.service.series_pass_file_service import compute_content_hash
from events.tasks import cleanup_expired_payments, release_unpaid_reservation
from events.tests.cart_helpers import to_cart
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
from webhooks.models import OutboundEvent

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


@pytest.mark.parametrize("cancelled", [1, 2], ids=["one-ticket-left", "no-ticket-left"])
def test_resume_gives_a_link_only_while_a_ticket_is_left_to_pay(
    stripe_api: FakeStripe, event: Event, buyer: RevelUser, cancelled: int
) -> None:
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=None)
    tier = make_tier(event, allow_user_cancellation=True)
    payload = to_cart(tier, {"tickets": [{"guest_name": "Ada"}, {"guest_name": "Bo"}]})
    response = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=event.pk)
    assert response.status_code == 200, response.content
    _open_session(buyer, response.json()["reservation_id"])
    for ticket in Ticket.objects.filter(user=buyer).order_by("pk")[:cancelled]:
        assert post_json(client_for(buyer), "cancel_my_ticket", ticket_id=ticket.pk).status_code == 200
    first = Payment.objects.filter(user=buyer).order_by("ticket_id")[0]
    assert first.status == Payment.PaymentStatus.PENDING

    response = resume(buyer, first.pk)

    assert response.status_code == (200 if cancelled == 1 else 404), response.content
    assert ("checkout_url" in response.json()) is (cancelled == 1)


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


def test_a_repeated_occurrence_cancel_releases_what_the_first_run_left(
    stripe_api: FakeStripe, org: Organization, buyer: RevelUser
) -> None:
    start = (timezone.now() + timedelta(days=7)).replace(microsecond=0)
    rule = RecurrenceRule.objects.create(frequency=RecurrenceRule.Frequency.DAILY, interval=1, dtstart=start)
    series = EventSeries.objects.create(organization=org, name="Daily", slug="daily", recurrence_rule=rule)
    occurrence = make_event(org, event_series=series, start=start, end=start + timedelta(hours=2))
    _reserved(buyer, make_tier(occurrence))

    def cancel(*, run_on_commit: bool) -> None:
        with TestCase.captureOnCommitCallbacks(execute=run_on_commit):
            response = post_json(
                client_for(org.owner),
                "cancel_series_occurrence",
                {"occurrence_date": start.isoformat()},
                slug=org.slug,
                series_id=series.pk,
            )
        assert response.status_code == 200, response.content

    cancel(run_on_commit=False)
    assert Ticket.objects.get(user=buyer).status == Ticket.TicketStatus.PENDING

    cancel(run_on_commit=True)

    _assert_released(buyer, occurrence)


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


def _number_the_refunds(stripe_api: FakeStripe) -> None:
    """Give each faked Stripe refund its own id, as Stripe does."""
    numbers = itertools.count(1)
    stripe_api.refund.side_effect = lambda **kwargs: MagicMock(id=f"re_{next(numbers)}")


def _refunded_minor_units(stripe_api: FakeStripe) -> list[int]:
    return sorted(c.kwargs["amount"] for c in stripe_api.refund.call_args_list)


def _open_pass_session(buyer: RevelUser, reservation_id: str) -> str:
    response = pass_session_step(buyer, reservation_id)
    assert response.status_code == 200, response.content
    return Payment.objects.filter(reservation_id=reservation_id).values_list("stripe_session_id", flat=True)[0]


def _assert_pass_ended(buyer: RevelUser, series_pass: SeriesPass) -> None:
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 0
    assert [t.status for t in Ticket.objects.filter(user=buyer)] == [Ticket.TicketStatus.CANCELLED] * 3


def test_payment_after_every_pass_event_is_cancelled_with_refunds_is_refunded(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    _number_the_refunds(stripe_api)
    series_pass, events = make_series_pass(event_series)
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))
    for covered in events:
        _cancel(covered, refund_tickets=True)
    _assert_pass_ended(buyer, series_pass)

    assert pay(session_id, 3000).status_code == 200

    _assert_pass_ended(buyer, series_pass)
    assert _refunded_minor_units(stripe_api) == [1000, 1000, 1000]


def test_pass_payment_that_arrives_before_the_release_work_runs_ends_the_pass(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    _number_the_refunds(stripe_api)
    series_pass, events = make_series_pass(event_series)
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))
    held_back = [callback for covered in events for callback in _cancel(covered, run_on_commit=False)]
    # An event linked after the purchase: an activation would backfill a ticket for it.
    extra = make_event(org, event_series=event_series, max_attendees=100)
    SeriesPassTierLink.objects.create(series_pass=series_pass, event=extra, tier=make_tier(extra))

    assert pay(session_id, 3000).status_code == 200

    _assert_pass_ended(buyer, series_pass)
    assert _refunded_minor_units(stripe_api) == [1000, 1000, 1000]
    assert [_sold(tier) for tier in TicketTier.objects.filter(event__in=events)] == [0, 0, 0]

    run_held_back(held_back)

    _assert_pass_ended(buyer, series_pass)
    assert HeldSeriesPass.objects.get(user=buyer).price_paid == Decimal("30.00")
    assert [_sold(tier) for tier in TicketTier.objects.filter(event__in=events)] == [0, 0, 0]
    assert len(stripe_api.refund.call_args_list) == 3


def test_partly_released_pass_keeps_its_open_session_and_refunds_only_the_cancelled_share(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series)
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))

    _cancel(events[0])

    _assert_released(buyer, events[0])
    stripe_api.expire.assert_not_called()
    assert pay(session_id, 3000).status_code == 200
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    statuses = [Ticket.objects.get(user=buyer, event=e).status for e in events]
    assert statuses == [Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.ACTIVE]
    assert _refunded_minor_units(stripe_api) == [1000]


def test_session_of_a_batch_is_expired_once_after_both_tickets_are_released(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=None)
    payload = to_cart(tier, {"tickets": [{"guest_name": "Ada"}, {"guest_name": "Bo"}]})
    response = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=event.pk)
    assert response.status_code == 200, response.content
    session_id = _open_session(buyer, response.json()["reservation_id"])
    seen: list[list[str]] = []
    stripe_api.expire.side_effect = lambda *args, **kwargs: seen.append(
        list(Ticket.objects.filter(user=buyer).values_list("status", flat=True))
    )

    _cancel(event)

    assert stripe_api.expired_session_ids() == [session_id]
    assert seen == [[Ticket.TicketStatus.CANCELLED] * 2]
    assert _sold(tier) == 0


def test_release_work_releases_nothing_after_the_event_is_opened_again(
    stripe_api: FakeStripe, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    reservation_id = _reserved(buyer, tier)
    held_back = _cancel(event, run_on_commit=False)
    reopened = post_json(
        client_for(event.organization.owner),
        "update_event_status",
        {},
        event_id=event.pk,
        status=Event.EventStatus.OPEN.value,
    )
    assert reopened.status_code == 200, reopened.content

    run_held_back(held_back)
    release_unpaid_reservation(str(Ticket.objects.get(user=buyer).pk))  # a job that was already queued

    assert Ticket.objects.get(user=buyer).status == Ticket.TicketStatus.PENDING
    assert Payment.objects.get(reservation_id=reservation_id).status == Payment.PaymentStatus.PENDING
    assert _sold(tier) == 1


def test_unpaid_pass_with_an_attended_event_stays_open_when_the_other_events_are_cancelled(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    assert reserve_pass(buyer, series_pass).status_code == 200
    Ticket.objects.filter(user=buyer, event=events[0]).update(status=Ticket.TicketStatus.CHECKED_IN)

    for covered in events[1:]:
        _cancel(covered)
        _assert_released(buyer, covered)

    assert Ticket.objects.get(user=buyer, event=events[0]).status == Ticket.TicketStatus.CHECKED_IN
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 1


def test_unpaid_pass_ends_when_the_attended_event_is_cancelled_last(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    assert reserve_pass(buyer, series_pass).status_code == 200
    Ticket.objects.filter(user=buyer, event=events[0]).update(status=Ticket.TicketStatus.CHECKED_IN)
    for covered in events[1:]:
        _cancel(covered)

    _cancel(events[0], refund_tickets=True)

    _assert_pass_ended(buyer, series_pass)


def _session_with_only_a_released_row(
    stripe_api: FakeStripe, buyer: RevelUser, event_series: EventSeries
) -> tuple[str, dict[str, t.Any]]:
    """An open pass session whose other rows expired; return its id and the fields Stripe sends back."""
    series_pass, events = make_series_pass(event_series)
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))
    created = stripe_api.create.call_args.kwargs
    _cancel(events[0])
    Payment.objects.filter(user=buyer).update(expires_at=timezone.now() - timedelta(minutes=1))
    assert cleanup_expired_payments() == 2
    assert Payment.objects.get(user=buyer).status == Payment.PaymentStatus.FAILED
    return session_id, {key: created[key] for key in ("metadata", "success_url")}


def test_payment_of_a_pass_whose_other_places_expired_is_refunded_in_full(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    session_id, fields = _session_with_only_a_released_row(stripe_api, buyer, event_series)

    with capture_logs() as logs:
        assert pay(session_id, 3000, session_fields=fields).status_code == 200

    stripe_api.refund.assert_called_once()
    refund = stripe_api.refund.call_args.kwargs
    assert refund["payment_intent"] == f"pi_{session_id}"
    assert "amount" not in refund  # the whole charge
    assert not Ticket.objects.filter(user=buyer).exclude(status=Ticket.TicketStatus.CANCELLED).exists()
    # The line that the alert points to, with the fields of a session with no rows (#1489).
    assert [line for line in logs if line["event"] == "stripe_session_paid_without_payments"] == [
        {
            "event": "stripe_session_paid_without_payments",
            "log_level": "error",
            "session_id": session_id,
            "payment_intent_id": f"pi_{session_id}",
            "organization_id": str(org.pk),
            "charged_minor_units": 3000,
            "currency": "eur",
            "refund_eligible": True,
        }
    ]


def test_lost_refund_job_of_a_released_session_logs_the_ids_for_a_manual_refund(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    session_id, fields = _session_with_only_a_released_row(stripe_api, buyer, event_series)

    with patch("events.tasks.refunds.refund_orphaned_checkout_session.delay", side_effect=RuntimeError("broker")):
        with capture_logs() as logs:
            assert pay(session_id, 3000, session_fields=fields).status_code == 200

    stripe_api.refund.assert_not_called()
    (failed,) = [line for line in logs if line["event"] == "orphaned_checkout_refund_dispatch_failed"]
    assert failed["log_level"] == "error"
    assert (failed["session_id"], failed["payment_intent_id"], failed["organization_id"]) == (
        session_id,
        f"pi_{session_id}",
        str(org.pk),
    )


def test_pass_that_costs_less_than_the_online_minimum_after_a_release_is_refused(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series)
    SeriesPass.objects.filter(pk=series_pass.pk).update(price=Decimal("1.50"))
    reservation_id = _reserved_pass(buyer, series_pass)
    for covered in events[1:]:
        _cancel(covered)

    response = pass_session_step(buyer, reservation_id)

    assert response.status_code == 400, response.content
    stripe_api.create.assert_not_called()


def _pass_price(buyer: RevelUser) -> Decimal:
    return HeldSeriesPass.objects.get(user=buyer).price_paid


def _reserved_offline_pass(
    buyer: RevelUser, event_series: EventSeries, price: str = "30.00"
) -> tuple[SeriesPass, list[Event]]:
    """An unpaid offline pass of three events, the soonest event first."""
    series_pass, events = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    SeriesPass.objects.filter(pk=series_pass.pk).update(price=Decimal(price))
    for days, covered in enumerate(events, start=10):
        start = timezone.now() + timedelta(days=days)
        Event.objects.filter(pk=covered.pk).update(start=start, end=start + timedelta(hours=2))
        covered.refresh_from_db()
    assert reserve_pass(buyer, series_pass).status_code == 200
    assert _pass_price(buyer) == Decimal(price)
    return series_pass, events


def _confirm_offline_pass(buyer: RevelUser, series_pass: SeriesPass, *, status_code: int = 200) -> None:
    held_pass = HeldSeriesPass.objects.get(user=buyer)
    response = post_json(
        client_for(series_pass.event_series.organization.owner),
        "confirm_series_pass_payment",
        series_id=series_pass.event_series_id,
        held_pass_id=held_pass.pk,
    )
    assert response.status_code == status_code, response.content


@pytest.mark.parametrize("refund_tickets", [False, True], ids=["without-refunds", "with-refunds"])
@pytest.mark.parametrize(
    ("order", "prices"),
    [((0, 1), ("6.66", "3.33")), ((2, 1), ("6.67", "3.33"))],
    ids=["soonest-first", "latest-first"],
)
def test_unpaid_offline_pass_costs_less_after_each_cancelled_event(
    org: Organization,
    event_series: EventSeries,
    buyer: RevelUser,
    order: tuple[int, int],
    prices: tuple[str, str],
    refund_tickets: bool,
) -> None:
    """10.00 over three events is 3.34 + 3.33 + 3.33, and 6.67 over two is 3.33 + 3.34, the soonest event first."""
    _series_pass, events = _reserved_offline_pass(buyer, event_series, "10.00")

    for position, price in zip(order, prices, strict=True):
        _cancel(events[position], refund_tickets=refund_tickets)
        assert _pass_price(buyer) == Decimal(price)


def test_a_repeated_release_lowers_the_pass_price_once(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    _series_pass, events = _reserved_offline_pass(buyer, event_series)
    _cancel(events[0])
    assert _pass_price(buyer) == Decimal("20.00")

    release_unpaid_reservation(str(Ticket.objects.get(user=buyer, event=events[0]).pk))

    assert _pass_price(buyer) == Decimal("20.00")


def test_offline_confirmation_after_a_release_splits_the_lowered_price(
    settings: t.Any, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    series_pass, events = _reserved_offline_pass(buyer, event_series, "10.00")
    _cancel(events[2])

    _confirm_offline_pass(buyer, series_pass)

    active = Ticket.objects.filter(user=buyer, status=Ticket.TicketStatus.ACTIVE).order_by("event__start")
    assert [ticket.price_paid for ticket in active] == [Decimal("3.33"), Decimal("3.34")]
    assert _pass_price(buyer) == Decimal("6.67")
    sold = OutboundEvent.objects.get(type="series_pass.sold")
    assert (Decimal(sold.payload["amount"]), sold.payload["ticket_count"]) == (Decimal("6.67"), 2)


@pytest.mark.parametrize("refund_tickets", [False, True], ids=["without-refunds", "with-refunds"])
def test_a_confirmed_offline_pass_keeps_its_price(
    org: Organization, event_series: EventSeries, buyer: RevelUser, refund_tickets: bool
) -> None:
    series_pass, events = _reserved_offline_pass(buyer, event_series)
    _confirm_offline_pass(buyer, series_pass)

    _cancel(events[0], refund_tickets=refund_tickets)

    assert _pass_price(buyer) == Decimal("30.00")


def test_an_attended_ticket_of_an_unpaid_pass_keeps_its_share(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    _series_pass, events = _reserved_offline_pass(buyer, event_series)
    Ticket.objects.filter(user=buyer, event=events[0]).update(status=Ticket.TicketStatus.CHECKED_IN)

    _cancel(events[0], refund_tickets=True)
    assert _pass_price(buyer) == Decimal("30.00")


def test_a_pass_that_ends_keeps_its_last_price(org: Organization, event_series: EventSeries, buyer: RevelUser) -> None:
    series_pass, events = _reserved_offline_pass(buyer, event_series)

    for covered in events:
        _cancel(covered)

    _assert_pass_ended(buyer, series_pass)
    assert _pass_price(buyer) == Decimal("10.00")


@pytest.mark.parametrize("released_before_payment", [True, False], ids=["release-first", "payment-first"])
def test_online_pass_price_is_the_sum_of_the_payments_that_stay(
    settings: t.Any,
    stripe_api: FakeStripe,
    org: Organization,
    event_series: EventSeries,
    buyer: RevelUser,
    released_before_payment: bool,
) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    series_pass, _events = make_series_pass(event_series)
    SeriesPass.objects.filter(pk=series_pass.pk).update(price=Decimal("10.00"))
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))
    # The payment with the extra cent, for an event that then moved to a later date: a new split of the price would
    # give its ticket 3.33.
    released = Payment.objects.filter(user=buyer).select_related("ticket__event").order_by("-amount")[0]
    assert released.amount == Decimal("3.34")
    later = timezone.now() + timedelta(days=30)
    Event.objects.filter(pk=released.ticket.event_id).update(start=later, end=later + timedelta(hours=2))
    held_back = _cancel(released.ticket.event, run_on_commit=released_before_payment)
    assert _pass_price(buyer) == Decimal("6.66" if released_before_payment else "10.00")

    assert pay(session_id, 1000).status_code == 200

    assert _pass_price(buyer) == Decimal("6.66")
    assert _refunded_minor_units(stripe_api) == [334]
    sold = OutboundEvent.objects.get(type="series_pass.sold")
    assert (Decimal(sold.payload["amount"]), sold.payload["ticket_count"]) == (Decimal("6.66"), 2)
    if not released_before_payment:
        run_held_back(held_back)
        assert _pass_price(buyer) == Decimal("6.66")


@pytest.mark.parametrize("refund_tickets", [False, True], ids=["without-refunds", "with-refunds"])
def test_offline_confirmation_before_the_release_work_runs_confirms_only_the_other_events(
    org: Organization, event_series: EventSeries, buyer: RevelUser, refund_tickets: bool
) -> None:
    series_pass, events = _reserved_offline_pass(buyer, event_series)
    held_back = _cancel(events[0], refund_tickets=refund_tickets, run_on_commit=False)

    _confirm_offline_pass(buyer, series_pass)

    for _ in range(2):  # the second time, after the release work
        assert _pass_price(buyer) == Decimal("20.00")
        tickets = [Ticket.objects.get(user=buyer, event=covered) for covered in events]
        assert [ticket.status for ticket in tickets] == [
            Ticket.TicketStatus.CANCELLED,
            Ticket.TicketStatus.ACTIVE,
            Ticket.TicketStatus.ACTIVE,
        ]
        assert [ticket.price_paid for ticket in tickets[1:]] == [Decimal("10.00")] * 2
        assert [_sold(ticket.tier) for ticket in tickets] == [0, 1, 1]
        run_held_back(held_back)


def test_offline_confirmation_is_refused_when_every_event_is_cancelled(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = _reserved_offline_pass(buyer, event_series)
    held_back = [callback for covered in events for callback in _cancel(covered, run_on_commit=False)]

    _confirm_offline_pass(buyer, series_pass, status_code=400)

    run_held_back(held_back)
    _assert_pass_ended(buyer, series_pass)


def test_a_lower_pass_price_makes_new_pass_files(
    org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    _series_pass, events = _reserved_offline_pass(buyer, event_series)
    held_back = _cancel(events[0], run_on_commit=False)
    before = compute_content_hash(HeldSeriesPass.objects.get(user=buyer))

    run_held_back(held_back)

    assert _pass_price(buyer) == Decimal("20.00")
    assert compute_content_hash(HeldSeriesPass.objects.get(user=buyer)) != before


@pytest.mark.parametrize("release_first", [True, False], ids=["release-first", "payment-first"])
def test_cart_with_one_ticket_cancelled_by_the_buyer_is_released_and_refunded_once(
    stripe_api: FakeStripe, event: Event, buyer: RevelUser, release_first: bool
) -> None:
    _number_the_refunds(stripe_api)
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=None)
    tier = make_tier(event, allow_user_cancellation=True)
    payload = to_cart(tier, {"tickets": [{"guest_name": name} for name in ("Ada", "Bo", "Cy")]})
    response = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=event.pk)
    assert response.status_code == 200, response.content
    session_id = _open_session(buyer, response.json()["reservation_id"])
    own = Ticket.objects.filter(user=buyer).order_by("pk")[0]
    response = post_json(client_for(buyer), "cancel_my_ticket", ticket_id=own.pk)
    assert response.status_code == 200, response.content
    assert _sold(tier) == 2

    held_back = _cancel(event, run_on_commit=release_first)
    if release_first:
        assert stripe_api.expired_session_ids() == [session_id]
    assert pay(session_id, 3000).status_code == 200
    if not release_first:
        run_held_back(held_back)

    assert [ticket.status for ticket in Ticket.objects.filter(user=buyer)] == [Ticket.TicketStatus.CANCELLED] * 3
    assert _refunded_minor_units(stripe_api) == [1000, 1000, 1000]
    assert _sold(tier) == 0
    own.refresh_from_db()
    assert own.cancellation_source == CancellationSource.USER


def test_failed_webhook_on_a_partly_cancelled_pass_changes_nothing_and_its_retry_completes(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, buyer: RevelUser
) -> None:
    series_pass, events = make_series_pass(event_series)
    session_id = _open_pass_session(buyer, _reserved_pass(buyer, series_pass))
    held_back = _cancel(events[0], run_on_commit=False)

    # The step after the release and the activation, in the same transaction.
    with patch("events.service.banned_buyers.alert_staff_if_banned", side_effect=RuntimeError("lost")):
        assert pay(session_id, 3000).status_code == 500

    held_pass = HeldSeriesPass.objects.get(user=buyer)
    assert (held_pass.status, held_pass.price_paid) == (HeldSeriesPass.HeldSeriesPassStatus.PENDING, Decimal("30.00"))
    assert [t.status for t in Ticket.objects.filter(user=buyer)] == [Ticket.TicketStatus.PENDING] * 3
    stripe_api.refund.assert_not_called()

    assert pay(session_id, 3000).status_code == 200  # the same event id
    run_held_back(held_back)

    held_pass.refresh_from_db()
    assert (held_pass.status, held_pass.price_paid) == (HeldSeriesPass.HeldSeriesPassStatus.ACTIVE, Decimal("20.00"))
    statuses = [Ticket.objects.get(user=buyer, event=e).status for e in events]
    assert statuses == [Ticket.TicketStatus.CANCELLED, Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.ACTIVE]
    assert _refunded_minor_units(stripe_api) == [1000]
    assert [_sold(TicketTier.objects.get(event=e)) for e in events] == [0, 1, 1]


def test_payment_before_the_release_work_gives_the_discount_use_back_once(
    stripe_api: FakeStripe, org: Organization, event: Event, tier: TicketTier, buyer: RevelUser
) -> None:
    code = DiscountCode.objects.create(
        organization=org,
        code="SPRING",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
        times_used=1,  # another buyer's use, so a second release would show
    )
    session_id = _open_session(buyer, _reserved(buyer, tier, discount_code=code.code))
    code.refresh_from_db()
    assert code.times_used == 2
    held_back = _cancel(event, run_on_commit=False)

    assert pay(session_id, 900).status_code == 200

    code.refresh_from_db()
    assert code.times_used == 1
    run_held_back(held_back)
    code.refresh_from_db()
    assert code.times_used == 1
    assert _refunded_minor_units(stripe_api) == [900]
    _assert_released(buyer, event)


def test_event_with_only_released_tickets_cannot_be_deleted(event: Event, tier: TicketTier, buyer: RevelUser) -> None:
    """The CANCELLED tickets stay on record, as after a cancel with refunds (#1784)."""
    _reserved(buyer, tier)
    _cancel(event)

    response = client_for(event.organization.owner).delete(reverse("api:delete_event", kwargs={"event_id": event.pk}))

    assert response.status_code == 409, response.content
    assert Event.objects.filter(pk=event.pk).exists()
