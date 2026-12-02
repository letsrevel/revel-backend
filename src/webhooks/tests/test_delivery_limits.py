"""Tests for the drain lock, the bounded drain, the rate limits, the log leak guard and the relay queries."""

import logging
import typing as t
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from freezegun import freeze_time

from webhooks import tasks
from webhooks.models import Delivery, OutboundEvent
from webhooks.service import limits
from webhooks.service.delivery import drain_destination
from webhooks.service.relay import due_destination_ids, unfanned_event_ids
from webhooks.tests.helpers import SECRET, URL, make_deliveries, make_delivery, make_destination, response

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 12, 2, 12, 0, 30, tzinfo=UTC)


@pytest.fixture
def send() -> Iterator[MagicMock]:
    """Mock the HTTP call where the engine looks it up."""
    with patch("webhooks.service.delivery.safe_request", return_value=response(204)) as mock:
        yield mock


def test_second_drain_returns_zero_while_the_lock_is_held(send: MagicMock) -> None:
    """A held lock makes the drain a no-op. The foreign lock stays."""
    dest = make_destination()
    make_delivery(dest)
    cache.set(limits.lock_key(dest.id), "someone-else", 120)

    assert drain_destination(dest.id)[0] == 0

    send.assert_not_called()
    assert Delivery.objects.get().status == "pending"
    assert cache.get(limits.lock_key(dest.id)) == "someone-else"


def test_lock_is_released_after_a_drain(send: MagicMock) -> None:
    """The drain deletes its own lock."""
    dest = make_destination()
    make_delivery(dest)
    drain_destination(dest.id)
    assert cache.get(limits.lock_key(dest.id)) is None


def test_release_does_not_delete_a_lock_owned_by_another_token(send: MagicMock) -> None:
    """If the lock expired and another worker took it mid-drain, our release leaves it."""
    dest = make_destination()
    make_delivery(dest)
    key = limits.lock_key(dest.id)

    def steal(*_: t.Any, **__: t.Any) -> t.Any:
        cache.set(key, "foreign-token", 120)
        return response(204)

    send.side_effect = steal
    drain_destination(dest.id)

    assert cache.get(key) == "foreign-token"
    assert Delivery.objects.get().status == "succeeded"


def test_bounded_drain_redispatches_when_rows_remain(send: MagicMock) -> None:
    """When MAX_BATCHES stops the loop and rows are still due, the lock is released and a new drain starts."""
    dest = make_destination()
    make_deliveries(dest, 11)
    seen_lock: list[object] = []
    with (
        patch("webhooks.service.delivery.MAX_BATCHES", 1),
        patch(
            "webhooks.tasks.drain.delay", side_effect=lambda _id: seen_lock.append(cache.get(limits.lock_key(dest.id)))
        ) as delay,
    ):
        assert tasks.drain(str(dest.id)) == 10

    delay.assert_called_once_with(str(dest.id))
    assert seen_lock == [None]  # The lock was released before the re-dispatch.
    assert Delivery.objects.filter(status="pending").count() == 1


def test_no_redispatch_when_rows_are_exhausted(send: MagicMock) -> None:
    """If the batch took the last row, no new drain starts."""
    dest = make_destination()
    make_deliveries(dest, 10)
    with patch("webhooks.service.delivery.MAX_BATCHES", 1), patch("webhooks.tasks.drain.delay") as delay:
        tasks.drain(str(dest.id))
    delay.assert_not_called()


def test_time_limit_stops_the_loop_and_redispatches(send: MagicMock) -> None:
    """When the monotonic clock passes MAX_DRAIN_SECONDS, the loop stops before the next claim."""
    dest = make_destination()
    make_deliveries(dest, 11)
    ticks = iter([0.0, 0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0])
    with (
        patch("webhooks.service.delivery.time.monotonic", side_effect=lambda: next(ticks, 100.0)),
        patch("webhooks.tasks.drain.delay") as delay,
    ):
        assert tasks.drain(str(dest.id)) == 10
    delay.assert_called_once_with(str(dest.id))


def test_minute_bucket_pauses_until_the_next_minute(send: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """With one request per minute, the second request waits. Its rows go back without an attempt."""
    monkeypatch.setattr(limits, "RATE_PER_MINUTE", 1)
    with freeze_time(T0):
        dest = make_destination()
        make_deliveries(dest, 11)
        assert drain_destination(dest.id)[0] == 11

    dest.refresh_from_db()
    resume = T0.replace(second=0) + timedelta(minutes=1)
    assert send.call_count == 1
    assert dest.paused_until == resume
    assert Delivery.objects.filter(status="succeeded").count() == 10
    waiting = Delivery.objects.get(status="pending")
    assert (waiting.attempts, waiting.next_attempt_at) == (0, resume)
    assert dest.consecutive_failures == 0


def test_daily_cap_pauses_until_utc_midnight(send: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the daily cap the destination pauses until the next UTC midnight."""
    monkeypatch.setattr(limits, "DAILY_CAP", 1)
    with freeze_time(T0):
        dest = make_destination()
        make_deliveries(dest, 11)
        drain_destination(dest.id)

    dest.refresh_from_db()
    assert send.call_count == 1
    assert dest.paused_until == T0.replace(hour=0, minute=0, second=0) + timedelta(days=1)
    assert Delivery.objects.filter(status="pending", attempts=0).count() == 1


def test_no_leak_of_the_url_or_token_in_logs_or_fields(send: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    """A success, a retry, a gone and a render error never put the URL or the token in a log or a stored field."""
    for name in (None, "httpx", "httpcore", "webhooks"):
        caplog.set_level(logging.DEBUG, logger=name)  # Restored after the test.

    ok = make_destination(name="ok")
    make_delivery(ok)
    retry = make_destination(name="retry")
    make_delivery(retry)
    gone = make_destination(name="gone")
    make_delivery(gone)
    broken = make_destination(name="broken")
    make_delivery(broken)
    answers = {ok.id: 204, retry.id: 500, gone.id: 404}
    current: list[uuid.UUID] = []

    send.side_effect = lambda *a, **k: response(answers[current[0]])
    for dest in (ok, retry, gone):
        current[:] = [dest.id]
        drain_destination(dest.id)
    with patch("webhooks.service.delivery.catalog.render", side_effect=RuntimeError(f"boom {URL}")):
        drain_destination(broken.id)

    assert caplog.records, "the engine should log something"
    assert any(r.name.startswith("webhooks") for r in caplog.records)
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert URL not in record.getMessage()
        assert SECRET not in str(record.__dict__)
    for delivery in Delivery.objects.all():
        assert SECRET not in delivery.error_class
    gone.refresh_from_db()
    assert SECRET not in gone.disabled_reason
    assert Delivery.objects.get(destination=broken).error_class == "RuntimeError"
    assert Delivery.objects.get(destination=broken).status == "failed"


def test_render_error_does_not_crash_the_drain(send: MagicMock) -> None:
    """A delivery that cannot render fails alone. The other rows of its batch and the next batch still go."""
    dest = make_destination()
    make_deliveries(dest, 11)
    calls = {"n": 0}
    real = __import__("webhooks.catalog", fromlist=["render"]).render

    def flaky(event: t.Any, destination: t.Any) -> t.Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("bad")
        return real(event, destination)

    with patch("webhooks.service.delivery.catalog.render", side_effect=flaky):
        drain_destination(dest.id)

    assert Delivery.objects.filter(status="failed", error_class="ValueError").count() == 1
    assert Delivery.objects.filter(status="succeeded").count() == 10


def test_unknown_type_is_given_back_not_failed(send: MagicMock) -> None:
    """A worker older than the emitter (rolling deploy) releases the row for an upgraded worker."""
    dest = make_destination()
    known = make_delivery(dest, message="known")
    unknown = make_delivery(dest, message="new")
    OutboundEvent.objects.filter(pk=unknown.event_id).update(type="future.type")

    drain_destination(dest.id)

    unknown.refresh_from_db()
    assert unknown.status == "pending"
    assert unknown.attempts == 0
    assert unknown.next_attempt_at > datetime.now(UTC)
    assert Delivery.objects.get(pk=known.pk).status == "succeeded"


def test_due_destination_ids_filters() -> None:
    """Only enabled, unpaused destinations with due rows are listed, once each."""
    now = datetime.now(UTC)
    due = make_destination(name="due")
    make_deliveries(due, 2)
    past_pause = make_destination(name="past", paused_until=now - timedelta(minutes=1))
    make_delivery(past_pause)
    paused = make_destination(name="paused", paused_until=now + timedelta(minutes=5))
    make_delivery(paused)
    disabled = make_destination(name="disabled", enabled=False)
    make_delivery(disabled)
    future = make_destination(name="future")
    make_delivery(future, next_attempt_at=now + timedelta(hours=1))
    done = make_destination(name="done")
    make_delivery(done, status="succeeded")
    stuck = make_destination(name="stuck")
    make_delivery(stuck, status="sending", next_attempt_at=now - timedelta(seconds=1))

    ids = due_destination_ids(datetime.now(UTC) + timedelta(seconds=1))  # after setup: rows default to creation time

    assert sorted(ids) == sorted([due.id, past_pause.id, stuck.id])


def test_unfanned_event_ids_respects_the_grace_period() -> None:
    """Only events without fanned_out_at, older than the grace, are listed."""
    now = datetime.now(UTC)
    old = OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="old")
    done = OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="done", fanned_out_at=now)

    assert unfanned_event_ids(now + timedelta(seconds=10)) == []
    assert unfanned_event_ids(now + timedelta(seconds=300)) == [old.id]
    assert done.id not in unfanned_event_ids(now + timedelta(days=1))
