"""Races of the reservation release and the payment step: cancel, ban, session creation and purchase.

``transaction=True`` is required for all tests here: each thread uses its own connection and must see the
other's real commits and lock waits, which the rollback-wrapped default ``django_db`` transaction (one
connection, never committed) cannot provide.

Each test pauses one path while it holds its locks, starts the others, and waits until they block or finish.
The outcome is asserted first; the lock wait is asserted too, so a serial run cannot pass.
"""

import threading
import time
import typing as t
from decimal import Decimal
from uuid import UUID

import pytest
from django.db import close_old_connections, connection, transaction
from django.db.models import F
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    DiscountCode,
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
)
from events.service import (
    banned_buyers,
    event_update_service,
    reservation_release,
    series_pass_admin_service,
    stripe_service,
)
from events.service.series_pass_holder_service import confirm_held_pass_payment
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import (
    FakeStripe,
    client_for,
    fake_stripe,
    make_event,
    make_person,
    make_series_pass,
    make_stripe_ready,
    make_tier,
    pass_session_step,
    post_json,
    reserve_pass,
)
from events.tests.test_series_pass.test_backfill import _completed_checkout_event

pytestmark = pytest.mark.django_db(transaction=True)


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
    return make_event(org, max_tickets_per_user=None)


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return make_tier(event)


class _Pause:
    """Pause a connection right after the first statement matching ``predicate`` ran (its locks stay held)."""

    def __init__(self, predicate: t.Callable[[str], bool]) -> None:
        self.predicate = predicate
        self.reached = threading.Event()
        self.release = threading.Event()
        self._fired = False

    def __call__(self, execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        result = execute(sql, params, many, context)
        if not self._fired and self.predicate(sql):
            self._fired = True
            self.reached.set()
            self.release.wait(timeout=20)
        return result


def _locks(table: str) -> t.Callable[[str], bool]:
    """Match a row lock on ``table``."""
    return lambda sql: f'FROM "{table}"' in sql and ("FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql)


def _backends_waiting_on_a_lock() -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'"
        )
        return int(cursor.fetchone()[0])


def _blocks(thread: threading.Thread, *, waiting: int = 1) -> bool:
    """Wait until ``waiting`` backends wait on a lock (True), or ``thread`` finishes without that (False)."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _backends_waiting_on_a_lock() >= waiting:
            return True
        if not thread.is_alive():
            return False
        time.sleep(0.05)
    raise AssertionError("the thread neither finished nor waited on a lock")


class _Runner:
    """Run callables on their own threads/connections and collect result or exception per key."""

    def __init__(self) -> None:
        self.outcome: dict[str, tuple[str, t.Any]] = {}
        self.threads: list[threading.Thread] = []

    def start(self, key: str, fn: t.Callable[[], t.Any], pause: _Pause | None = None) -> threading.Thread:
        def target() -> None:
            try:
                if pause is None:
                    self.outcome[key] = ("ok", fn())
                else:
                    with connection.execute_wrapper(pause):
                        self.outcome[key] = ("ok", fn())
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertions
                self.outcome[key] = ("err", exc)
            finally:
                close_old_connections()
                connection.close()

        thread = threading.Thread(target=target, daemon=True)
        self.threads.append(thread)
        thread.start()
        return thread

    def join(self) -> None:
        for thread in self.threads:
            thread.join(timeout=30)
            assert not thread.is_alive(), "thread did not finish (stuck lock wait)"

    def assert_ok(self, key: str) -> t.Any:
        kind, value = self.outcome[key]
        assert kind == "ok", f"{key}: {value!r}"
        return value


def _reservation(buyer: RevelUser, tier: TicketTier, tickets: int = 1) -> UUID:
    payload = to_cart(tier, {"tickets": [{"guest_name": f"Guest {n}"} for n in range(tickets)]})
    response = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=tier.event_id)
    assert response.status_code == 200, response.content
    return UUID(response.json()["reservation_id"])


def _blacklist_without_signals(org: Organization, user: RevelUser) -> None:
    """A blacklist entry whose checkout-expiry job does not run by itself."""
    Blacklist.objects.bulk_create([Blacklist(organization=org, email=user.email, created_by=org.owner)])


def test_session_step_against_the_ban_job_takes_the_payment_rows_in_one_order(
    stripe_api: FakeStripe, org: Organization, tier: TicketTier
) -> None:
    """Guards the pk-ordered lock in ``claim_reservation_hold``."""
    buyer = make_person("ada")
    reservation_id = _reservation(buyer, tier, tickets=2)
    # Make the pk order the reverse of the physical row order: an UPDATE moves a row to the end of the table.
    first, second = Payment.objects.filter(reservation_id=reservation_id).values_list("pk", flat=True)
    high, low = UUID(int=2**128 - 1), UUID(int=1)
    Payment.objects.filter(pk=first).update(id=high)
    Payment.objects.filter(pk=second).update(id=low)
    _blacklist_without_signals(org, buyer)
    runner = _Runner()
    holding, let_go = threading.Event(), threading.Event()

    def hold_the_low_row() -> None:
        with transaction.atomic():
            list(Payment.objects.select_for_update(of=("self",)).filter(pk=low))
            holding.set()
            let_go.wait(timeout=20)

    runner.start("holder", hold_the_low_row)
    assert holding.wait(timeout=10)
    job = runner.start("job", lambda: banned_buyers.expire_checkouts_of_banned_buyers(org.pk))
    assert _blocks(job), runner.outcome
    step = runner.start("step", lambda: stripe_service.create_batch_session(reservation_id=reservation_id))
    step_blocked = _blocks(step, waiting=2)
    let_go.set()
    runner.join()

    runner.assert_ok("job")
    kind, error = runner.outcome["step"]
    assert kind == "err" and isinstance(error, HttpError) and error.status_code == 404, error
    stripe_api.create.assert_not_called()
    assert step_blocked


def test_ban_job_waits_for_a_session_step_in_flight_and_expires_its_session(
    stripe_api: FakeStripe, org: Organization, tier: TicketTier
) -> None:
    """Guards the lock without a ``stripe_session_id`` filter in ``expire_checkouts_of_banned_buyers``."""
    buyer = make_person("bea")
    reservation_id = _reservation(buyer, tier)
    in_stripe, stripe_answers = threading.Event(), threading.Event()
    new_session = stripe_api.create.side_effect

    def slow_create(**kwargs: t.Any) -> t.Any:
        in_stripe.set()
        stripe_answers.wait(timeout=20)
        return new_session(**kwargs)

    stripe_api.create.side_effect = slow_create
    runner = _Runner()
    runner.start("step", lambda: stripe_service.create_batch_session(reservation_id=reservation_id))
    assert in_stripe.wait(timeout=10), runner.outcome
    # The blacklist row commits here, and its receiver runs the job on this thread.
    ban = runner.start("ban", lambda: Blacklist.objects.create(organization=org, email=buyer.email))
    ban_blocked = _blocks(ban)
    stripe_answers.set()
    runner.join()

    runner.assert_ok("step")
    runner.assert_ok("ban")
    session_id = Payment.objects.get(reservation_id=reservation_id).stripe_session_id
    assert session_id
    assert stripe_api.expired_session_ids() == [session_id]
    assert ban_blocked


def _pending_pass(series: EventSeries, payment_method: str) -> tuple[SeriesPass, list[Ticket]]:
    """A reserved pass of two events that are now CANCELLED; another holder is counted on the pass too."""
    series_pass, events = make_series_pass(series, payment_method, events=2)
    buyer = make_person("cleo")
    response = reserve_pass(buyer, series_pass)
    assert response.status_code == 200, response.content
    SeriesPass.objects.filter(pk=series_pass.pk).update(quantity_sold=F("quantity_sold") + 1)
    Event.objects.filter(pk__in=[e.pk for e in events]).update(status=Event.EventStatus.CANCELLED)
    return series_pass, list(Ticket.objects.filter(user=buyer))


def _release(ticket: Ticket) -> t.Callable[[], None]:
    return lambda: reservation_release.cancel_ticket_of_cancelled_event(ticket.pk, cancelled_by=None, pending_only=True)


@pytest.mark.parametrize("payment_method", [TicketTier.PaymentMethod.OFFLINE, TicketTier.PaymentMethod.ONLINE])
def test_two_release_jobs_on_the_last_tickets_of_a_pass_end_it_once(
    org: Organization, event_series: EventSeries, payment_method: str
) -> None:
    """Guards the HeldSeriesPass lock in ``cancel_ticket_of_cancelled_event``.

    An offline pass has no Payment rows, so that lock alone serializes the jobs. For an online pass the
    reservation-wide Payment lock serializes them too.
    """
    series_pass, (first, second) = _pending_pass(event_series, payment_method)
    runner = _Runner()
    pause = _Pause(lambda sql: sql.startswith('UPDATE "events_ticket"'))
    runner.start("first", _release(first), pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    other = runner.start("second", _release(second))
    blocked = _blocks(other)
    pause.release.set()
    runner.join()

    runner.assert_ok("first")
    runner.assert_ok("second")
    assert HeldSeriesPass.objects.get().status == HeldSeriesPass.HeldSeriesPassStatus.CANCELLED
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 1
    assert blocked


@pytest.mark.parametrize("release_first", [True, False], ids=["release-first", "confirmation-first"])
def test_a_release_and_an_offline_confirmation_lower_the_pass_price_once(
    org: Organization, event_series: EventSeries, release_first: bool
) -> None:
    """Guards the HeldSeriesPass lock: whichever runs second sees what the first one released."""
    _series_pass, (cancelled, other) = _pending_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    Event.objects.filter(pk=other.event_id).update(status=Event.EventStatus.OPEN)
    held_pass = HeldSeriesPass.objects.select_related("series_pass", "user").get()

    def confirm() -> None:
        confirm_held_pass_payment(held_pass)

    jobs = {"release": _release(cancelled), "confirm": confirm}
    first, second = ("release", "confirm") if release_first else ("confirm", "release")
    runner = _Runner()
    pause = _Pause(lambda sql: sql.startswith('UPDATE "events_heldseriespass"'))
    runner.start(first, jobs[first], pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    blocked = _blocks(runner.start(second, jobs[second]))
    pause.release.set()
    runner.join()

    runner.assert_ok(first)
    runner.assert_ok(second)
    held_pass.refresh_from_db()
    assert (held_pass.status, held_pass.price_paid) == (HeldSeriesPass.HeldSeriesPassStatus.ACTIVE, Decimal("10.00"))
    cancelled.refresh_from_db()
    other.refresh_from_db()
    assert cancelled.status == Ticket.TicketStatus.CANCELLED
    assert (other.status, other.price_paid) == (Ticket.TicketStatus.ACTIVE, Decimal("10.00"))
    assert blocked


def test_a_ticket_checked_in_during_its_release_keeps_the_pass(org: Organization, event_series: EventSeries) -> None:
    """Guards the order in ``cancel_ticket_of_cancelled_event``: the pass ends only after the ticket lock."""
    series_pass, (first, last) = _pending_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    _release(first)()
    runner = _Runner()
    pause = _Pause(_locks("events_seriespass"))
    runner.start("release", _release(last), pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    # A check-in locks the tier and the ticket, not the pass, so it commits while the release holds the pass.
    Ticket.objects.filter(pk=last.pk).update(status=Ticket.TicketStatus.CHECKED_IN)
    pause.release.set()
    runner.join()

    runner.assert_ok("release")
    last.refresh_from_db()
    assert last.status == Ticket.TicketStatus.CHECKED_IN
    assert HeldSeriesPass.objects.get().status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
    series_pass.refresh_from_db()
    assert series_pass.quantity_sold == 2


def test_two_release_jobs_of_one_batch_expire_its_session(
    stripe_api: FakeStripe, org: Organization, event: Event, tier: TicketTier
) -> None:
    """Guards the lock of all the reservation's Payment rows in ``cancel_ticket_of_cancelled_event``.

    The cart has two tiers, so no tier lock serializes the two jobs.
    """
    buyer = make_person("dora")
    other_tier = make_tier(event, name="Other")
    carts = [to_cart(cart_tier, {"tickets": [{"guest_name": "Guest"}]}) for cart_tier in (tier, other_tier)]
    payload = {"items": [item for cart in carts for item in cart["items"]]}
    response = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=event.pk)
    assert response.status_code == 200, response.content
    reservation_id = UUID(response.json()["reservation_id"])
    stripe_service.create_batch_session(reservation_id=reservation_id)
    session_id = Payment.objects.filter(reservation_id=reservation_id)[0].stripe_session_id
    Event.objects.filter(pk=event.pk).update(status=Event.EventStatus.CANCELLED)
    first, second = Ticket.objects.filter(user=buyer)
    runner = _Runner()
    # Hold the first job after it looked for a payable row of the session: its own release is not committed.
    pause = _Pause(lambda sql: 'AS "a" FROM "events_payment" INNER JOIN "events_ticket"' in sql)
    runner.start("first", _release(first), pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    other = runner.start("second", _release(second))
    blocked = _blocks(other)
    pause.release.set()
    runner.join()

    runner.assert_ok("first")
    runner.assert_ok("second")
    assert stripe_api.expired_session_ids() == [session_id]
    assert blocked


def test_tier_link_during_a_webhook_release_and_a_purchase_do_not_deadlock(
    org: Organization, event_series: EventSeries
) -> None:
    """Guards the SeriesPass lock in ``lock_for_completed_session``."""
    series_pass, events = make_series_pass(event_series)
    buyer = make_person("elle")
    response = reserve_pass(buyer, series_pass)
    assert response.status_code == 200, response.content
    assert pass_session_step(buyer, response.json()["reservation_id"]).status_code == 200
    session_id = HeldSeriesPass.objects.get(user=buyer).stripe_session_id
    Event.objects.filter(pk=events[0].pk).update(status=Event.EventStatus.CANCELLED)
    extra = make_event(org, event_series=event_series, max_attendees=100)
    # The lowest pk: a purchase that sees the new link locks this tier before the others.
    extra_tier = TicketTier.objects.create(
        id=UUID(int=1),
        event=extra,
        name="Extra",
        price=Decimal("10.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
        total_quantity=20,
    )
    other_buyer = make_person("fay")

    def complete_checkout() -> None:
        checkout = _completed_checkout_event(session_id)
        StripeEventHandler(checkout).handle_checkout_session_completed(checkout)

    def purchase() -> None:
        bought = reserve_pass(other_buyer, series_pass)
        assert bought.status_code == 200, bought.content

    def link() -> None:
        series_pass_admin_service.add_tier_links(
            SeriesPass.objects.get(pk=series_pass.pk), [{"event_id": extra.pk, "tier_id": extra_tier.pk}]
        )

    runner = _Runner()
    pause = _Pause(_locks("events_tickettier"))
    runner.start("webhook", complete_checkout, pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    linking = runner.start("link", link)
    link_blocked = _blocks(linking)
    buying = runner.start("purchase", purchase)
    purchase_blocked = _blocks(buying, waiting=1 + link_blocked)
    pause.release.set()
    runner.join()

    runner.assert_ok("webhook")
    runner.assert_ok("link")
    runner.assert_ok("purchase")
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    assert SeriesPassTierLink.objects.filter(series_pass=series_pass).count() == 4
    assert link_blocked and purchase_blocked


def test_checkout_that_waits_for_an_event_cancel_is_refused_and_leaves_nothing(
    org: Organization, event: Event, tier: TicketTier
) -> None:
    """Guards ``BatchTicketService._assert_event_not_cancelled``."""
    code = DiscountCode.objects.create(
        organization=org,
        code="SPRING",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10"),
    )
    buyer = make_person("gil")
    runner = _Runner()
    pause = _Pause(_locks("events_event"))

    def cancel() -> None:
        event_update_service.update_status(event, Event.EventStatus.CANCELLED)

    def checkout() -> tuple[int, bytes]:
        payload = to_cart(tier, {"tickets": [{"guest_name": "Gil"}], "discount_code": code.code})
        answer = post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=event.pk)
        return answer.status_code, answer.content

    runner.start("cancel", cancel, pause)
    assert pause.reached.wait(timeout=10), runner.outcome
    buying = runner.start("checkout", checkout)
    blocked = _blocks(buying)
    pause.release.set()
    runner.join()

    runner.assert_ok("cancel")
    status, body = runner.assert_ok("checkout")
    assert status == 400, body
    assert not Ticket.objects.exists()
    assert not Payment.objects.exists()
    assert TicketTier.objects.get(pk=tier.pk).quantity_sold == 0
    code.refresh_from_db()
    assert code.times_used == 0
    assert blocked
