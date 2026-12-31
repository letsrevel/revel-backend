"""The activation of a series pass locks all its tiers and events before its first ticket number (#2072).

A buyer whose pass was extended during the checkout gets the missing tickets at the activation (the backfill).
The backfill numbers them, so the event locks of the other tickets must come before it.

``transaction=True`` is required: each thread uses its own connection and must see the real lock waits and commits
of the other one.
"""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    MembershipTier,
    Organization,
    Payment,
    SeriesPass,
    Ticket,
    TicketNumberSequence,
    TicketTier,
)
from events.service.series_pass_holder_service import confirm_held_pass_payment, lock_before_activation
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from events.tests.test_series_pass.test_backfill import (  # noqa: F401  (fixture)
    _completed_checkout_event,
    _make_covered_event,
    _make_pass,
    _purchase_online,
    stripe_connected_organization,
)

pytestmark = pytest.mark.django_db(transaction=True)

ONLINE, OFFLINE = TicketTier.PaymentMethod.ONLINE, TicketTier.PaymentMethod.OFFLINE


def _user(name: str) -> RevelUser:
    return RevelUser.objects.create_user(username=name, email=f"{name}@example.com", password="x", email_verified=True)


def _pay(session_id: str) -> t.Callable[[], None]:
    def run() -> None:
        with transaction.atomic():
            event = _completed_checkout_event(session_id)
            StripeEventHandler(event).handle_checkout_session_completed(event)

    return run


def _race(first: t.Callable[[], t.Any], second: t.Callable[[], t.Any]) -> None:
    """Stop ``first`` when it holds the number sequence, start ``second``, and let both finish."""
    pause = _Pause(lambda sql: "FOR UPDATE" in sql and "events_ticketnumbersequence" in sql)
    runner = _Runner()
    runner.start("first", first, pause)
    assert pause.reached.wait(timeout=15), runner.outcome
    _assert_waits_on_lock(runner.start("second", second))
    pause.release.set()
    runner.join()
    assert {key: outcome for key, (outcome, _) in runner.outcome.items()} == {"first": "ok", "second": "ok"}, (
        runner.outcome
    )


def _extend(series_pass: SeriesPass, slug: str = "wb-new") -> None:
    """Link one more event while the buyers are at the checkout."""
    series = series_pass.event_series
    with patch("notifications.signals.series_pass.send_series_pass_extended"):
        _make_covered_event(series.organization, series, series_pass, slug)


def _plain_payment(event: Event, tier: TicketTier) -> str:
    """One pending online ticket of another buyer; returns its session id."""
    buyer = _user("solo")
    [ticket] = Ticket.objects.bulk_create(
        [Ticket(event=event, tier=tier, user=buyer, status=Ticket.TicketStatus.PENDING, guest_name="")]
    )
    Payment.objects.create(
        id=uuid.uuid4(),
        ticket=ticket,
        user=buyer,
        stripe_session_id="cs_solo",
        amount=Decimal("5"),
        platform_fee=0,
        currency="EUR",
        status=Payment.PaymentStatus.PENDING,
    )
    return "cs_solo"


def _solo_tier(event: Event) -> TicketTier:
    return TicketTier.objects.create(
        event=event, name="Solo", price=Decimal("5"), currency="EUR", payment_method=ONLINE
    )


def _assert_all_issued(count: int) -> None:
    tickets = Ticket.objects.order_by("ticket_number")
    assert set(tickets.values_list("status", flat=True)) == {Ticket.TicketStatus.ACTIVE}
    assert list(tickets.values_list("ticket_number", flat=True)) == list(range(1, count + 1))


@pytest.mark.parametrize("same_tier", [True, False])
def test_an_extended_pass_payment_and_a_plain_payment_both_complete(
    stripe_connected_organization: Organization,  # noqa: F811
    event_series: EventSeries,
    revel_user: RevelUser,
    same_tier: bool,
) -> None:
    series_pass = _make_pass(stripe_connected_organization, event_series, ONLINE, "wb")
    _purchase_online(series_pass, revel_user, "cs_pass")
    _extend(series_pass)
    event = Event.objects.get(slug="wb-0")
    tier = TicketTier.objects.get(event=event, name="Tier wb-0") if same_tier else _solo_tier(event)
    session = _plain_payment(event, tier)

    _race(_pay("cs_pass"), _pay(session))

    _assert_all_issued(4)  # two covered events, the backfilled one, and the plain ticket


def test_two_extended_pass_payments_both_complete(
    stripe_connected_organization: Organization,  # noqa: F811
    event_series: EventSeries,
    revel_user: RevelUser,
) -> None:
    series_pass = _make_pass(stripe_connected_organization, event_series, ONLINE, "wb")
    _purchase_online(series_pass, revel_user, "cs_pass_a")
    _purchase_online(series_pass, _user("second"), "cs_pass_b")
    _extend(series_pass)

    _race(_pay("cs_pass_a"), _pay("cs_pass_b"))

    _assert_all_issued(6)


def test_an_extended_pass_payment_and_a_checkout_both_complete(
    stripe_connected_organization: Organization,  # noqa: F811
    event_series: EventSeries,
    revel_user: RevelUser,
) -> None:
    """The checkout takes the locks of a free ticket: the tier, the event, then the number sequence."""
    organization = stripe_connected_organization
    series_pass = _make_pass(organization, event_series, ONLINE, "wb")
    _purchase_online(series_pass, revel_user, "cs_pass")
    _extend(series_pass)
    event = Event.objects.get(slug="wb-0")
    tier = _solo_tier(event)
    TicketNumberSequence.objects.create(organization=organization, series="ORG")

    def checkout() -> None:
        with transaction.atomic():
            TicketTier.objects.select_for_update().get(pk=tier.pk)
            Event.objects.select_for_update().get(pk=event.pk)
            TicketNumberSequence.objects.select_for_update().get(organization=organization)

    _race(_pay("cs_pass"), checkout)

    _assert_all_issued(3)


def test_an_offline_pass_confirmation_and_a_plain_payment_both_complete(
    stripe_connected_organization: Organization,  # noqa: F811
    event_series: EventSeries,
    revel_user: RevelUser,
) -> None:
    organization = stripe_connected_organization
    series_pass = _make_pass(organization, event_series, OFFLINE, "wb")
    day = MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)
    TicketTier.objects.filter(event__slug="wb-0").update(grants_membership_tier=day)
    SeriesPassPurchaseService(series_pass, revel_user).purchase()
    held_pass = HeldSeriesPass.objects.get()
    _extend(series_pass)
    event = Event.objects.get(slug="wb-0")
    session = _plain_payment(event, _solo_tier(event))

    _race(lambda: confirm_held_pass_payment(held_pass), _pay(session))

    _assert_all_issued(4)


def test_the_locks_cover_a_draft_event_that_can_be_published_meanwhile(
    stripe_connected_organization: Organization,  # noqa: F811
    event_series: EventSeries,
    revel_user: RevelUser,
) -> None:
    series_pass = _make_pass(stripe_connected_organization, event_series, ONLINE, "wb")
    held_pass = _purchase_online(series_pass, revel_user, "cs_pass")
    _extend(series_pass)
    draft = Event.objects.get(slug="wb-new")
    Event.objects.filter(pk=draft.pk).update(status=Event.EventStatus.DRAFT)

    with CaptureQueriesContext(connection) as queries, transaction.atomic():
        lock_before_activation([held_pass], [])

    locks = [query["sql"] for query in queries.captured_queries if " FOR " in query["sql"]]
    assert ["events_seriespass" in locks[0], "events_tickettier" in locks[1], "events_event" in locks[2]] == [True] * 3
    assert len(locks) == 3
    assert draft.ticket_tiers.get(name="Tier wb-new").pk.hex in locks[1].replace("-", "")
    assert draft.pk.hex in locks[2].replace("-", "")
