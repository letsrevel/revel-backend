"""Retention sweep and beat rows (#1679)."""

from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service import retention

pytestmark = pytest.mark.django_db


def _event(key: str, age_days: int) -> OutboundEvent:
    event = OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key=key)
    OutboundEvent.objects.filter(pk=event.pk).update(created_at=timezone.now() - timedelta(days=age_days))
    return event


@override_settings(WEBHOOK_DELIVERY_RETENTION_DAYS=30)
def test_purge_deletes_only_old_events_and_their_deliveries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retention, "BATCH_SIZE", 1)
    destination = Destination(scope=Destination.Scope.OPERATOR, provider=Destination.Provider.DISCORD, name="ops")
    destination.set_credentials({"url": "https://discord.com/api/webhooks/1/x"})
    destination.save()
    old_a, old_b, fresh = _event("a", 31), _event("b", 40), _event("c", 29)
    for event in (old_a, old_b, fresh):
        Delivery.objects.create(event=event, destination=destination)

    assert retention.purge_old_events() == 2

    assert list(OutboundEvent.objects.values_list("pk", flat=True)) == [fresh.pk]
    assert list(Delivery.objects.values_list("event_id", flat=True)) == [fresh.pk]


@override_settings(WEBHOOK_DELIVERY_RETENTION_DAYS=30)
def test_purge_ends_events_of_a_type_removed_from_the_catalog() -> None:
    """An unknown-type event (unfanned, or with a pending delivery) is never fanned or sent, so retention ends it."""
    destination = Destination(scope=Destination.Scope.OPERATOR, provider=Destination.Provider.DISCORD, name="ops")
    destination.set_credentials({"url": "https://discord.com/api/webhooks/1/x"})
    destination.save()
    unfanned, delivered = _event("gone-1", 31), _event("gone-2", 31)
    OutboundEvent.objects.filter(pk__in=[unfanned.pk, delivered.pk]).update(type="removed.type")
    Delivery.objects.create(event=delivered, destination=destination)

    assert retention.purge_old_events() == 2

    assert not OutboundEvent.objects.exists()
    assert not Delivery.objects.exists()


def test_beat_rows_point_at_webhooks_tasks() -> None:
    tasks = dict(PeriodicTask.objects.filter(task__startswith="webhooks.").values_list("task", "enabled"))
    assert tasks == {"webhooks.relay": True, "webhooks.retention": True, "webhooks.dispatch_due_summaries": True}
    relay = PeriodicTask.objects.get(task="webhooks.relay")
    assert relay.interval is not None and (relay.interval.every, relay.interval.period) == (1, "minutes")


@override_settings(WEBHOOK_DELIVERY_RETENTION_DAYS=1)
def test_purge_keeps_events_younger_than_the_minimum_retention() -> None:
    """A weekly summary's dedup row must outlive its period, or the summary is sent again."""
    kept = _event("summary", retention.MIN_RETENTION_DAYS - 1)
    _event("old", retention.MIN_RETENTION_DAYS + 1)

    assert retention.purge_old_events() == 1

    assert list(OutboundEvent.objects.values_list("pk", flat=True)) == [kept.pk]
