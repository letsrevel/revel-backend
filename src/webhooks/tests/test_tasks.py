"""Celery entry points: relay recovery, routing, and ids-only arguments (#1679)."""

import typing as t
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from celery import Task
from django.conf import settings
from django.utils import timezone

from revel.celery import app
from webhooks import tasks
from webhooks.models import Delivery, OutboundEvent
from webhooks.service.emit import emit
from webhooks.tests.helpers import SECRET, URL, make_delivery, make_destination, response

pytestmark = pytest.mark.django_db

WEBHOOK_TASKS = ("webhooks.fan_out", "webhooks.drain", "webhooks.relay", "webhooks.retention")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]]:
    """Record every apply_async call instead of running the task."""
    calls: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]] = []

    def fake_apply_async(
        self: Task[t.Any, t.Any], args: t.Any = None, kwargs: t.Any = None, **_options: t.Any
    ) -> MagicMock:
        calls.append((self.name, tuple(args or ()), dict(kwargs or {})))
        return MagicMock()

    monkeypatch.setattr(Task, "apply_async", fake_apply_async)
    return calls


def test_relay_recovers_a_lost_fan_out(
    django_capture_on_commit_callbacks: t.Any, sent: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]]
) -> None:
    """The post-commit dispatch is lost (callback never run). The relay fans the event out later."""
    destination = make_destination()
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        event = emit("test.ping", None, {}, dedup_key="lost-1")
    assert event is not None and len(callbacks) == 1  # dropped on purpose
    OutboundEvent.objects.filter(pk=event.pk).update(created_at=timezone.now() - timedelta(minutes=5))

    tasks.relay()
    assert sent == [("webhooks.fan_out", (str(event.pk),), {})]

    sent.clear()
    assert tasks.fan_out(str(event.pk)) == 1
    assert Delivery.objects.filter(event=event, destination=destination).count() == 1
    assert sent == [("webhooks.drain", (str(destination.pk),), {})]


def test_relay_dispatches_due_destinations_and_skips_paused(
    sent: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]],
) -> None:
    """A rate-limited (paused) destination gets no drain from the relay until its pause ends."""
    due = make_destination(name="due")
    paused = make_destination(name="paused", paused_until=timezone.now() + timedelta(seconds=40))
    disabled = make_destination(name="off", enabled=False)
    for destination in (due, paused, disabled):
        make_delivery(destination, message=destination.name)

    tasks.relay()

    assert sent == [("webhooks.drain", (str(due.pk),), {})]


def test_relay_ignores_fresh_unfanned_events(sent: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]]) -> None:
    """An event younger than the grace period is left to its own post-commit dispatch."""
    OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="fresh")
    tasks.relay()
    assert sent == []


def test_relay_skips_unknown_types_so_they_cannot_starve_known_ones(
    monkeypatch: pytest.MonkeyPatch, sent: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]]
) -> None:
    """Older unfanned events of a type this worker does not know never fill the relay page."""
    from webhooks.service import relay

    monkeypatch.setattr(relay, "RELAY_LIMIT", 2)
    now = timezone.now()
    for i in range(2):
        unknown = OutboundEvent.objects.create(type="future.type", payload={}, dedup_key=f"unknown-{i}")
        OutboundEvent.objects.filter(pk=unknown.pk).update(created_at=now - timedelta(hours=2))
    known = OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="known")
    OutboundEvent.objects.filter(pk=known.pk).update(created_at=now - timedelta(minutes=5))

    tasks.relay()

    assert sent == [("webhooks.fan_out", (str(known.pk),), {})]


def test_every_webhooks_task_routes_to_the_configured_queue() -> None:
    """The app uses CELERY_TASK_ROUTES, whose ``webhooks.*`` glob sends every webhooks task to WEBHOOKS_QUEUE."""
    assert app.conf.task_routes == settings.CELERY_TASK_ROUTES == {"webhooks.*": {"queue": settings.WEBHOOKS_QUEUE}}
    for name in WEBHOOK_TASKS:
        assert name in app.tasks
        assert getattr(app.tasks[name], "queue", None) is None  # A task-level queue= would win over task_routes.
        assert app.amqp.router.route({}, name)["queue"].name == settings.WEBHOOKS_QUEUE


def test_task_arguments_and_results_carry_no_credentials(
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: t.Any,
    sent: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]],
) -> None:
    """Dispatched tasks get one id string each; the drain stores no result. No URL or token anywhere."""
    destination = make_destination()
    make_delivery(destination)
    waiting = make_destination(name="waiting")
    make_delivery(waiting)
    monkeypatch.setattr("webhooks.service.delivery.safe_request", MagicMock(return_value=response(204)))
    with django_capture_on_commit_callbacks(execute=True):
        event = emit("test.ping", None, {}, dedup_key="no-secrets")  # publishes webhooks.fan_out
    assert event is not None
    OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="lost")
    OutboundEvent.objects.filter(dedup_key="lost").update(created_at=timezone.now() - timedelta(minutes=5))

    tasks.fan_out(str(event.pk))  # publishes a drain for each subscribed destination
    result = tasks.drain(str(destination.pk))
    tasks.relay()  # publishes the lost fan-out and the drain of "waiting"

    assert isinstance(result, int)
    assert tasks.drain.ignore_result is True
    assert {name for name, _, _ in sent} == {"webhooks.fan_out", "webhooks.drain"}
    assert ("webhooks.fan_out", (str(event.pk),), {}) in sent
    assert ("webhooks.drain", (str(waiting.pk),), {}) in sent
    for _name, args, kwargs in sent:
        assert kwargs == {}
        assert len(args) == 1 and uuid.UUID(args[0])
    flat = repr(sent) + repr(result)
    assert SECRET not in flat and URL not in flat
