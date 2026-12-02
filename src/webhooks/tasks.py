"""Celery entry points for the webhooks app. Every task pins ``name=`` and returns an int."""

from uuid import UUID

from celery import shared_task
from django.utils import timezone

from webhooks.service import delivery, fanout, summaries
from webhooks.service import relay as relay_queries
from webhooks.service import retention as retention_service


@shared_task(name="webhooks.drain", ignore_result=True)
def drain(destination_id: str) -> int:
    """Send the due deliveries of one destination. Return the number handled.

    When a limit stopped the drain with due rows left, start the next drain at once.
    """
    handled, more = delivery.drain_destination(UUID(destination_id))
    if more:
        drain.delay(destination_id)
    return handled


@shared_task(name="webhooks.fan_out", ignore_result=False)
def fan_out(event_id: str) -> int:
    """Fan one event out, then start a drain for each destination that got a delivery."""
    destination_ids = fanout.fan_out(event_id)
    for destination_id in destination_ids:
        drain.delay(str(destination_id))
    return len(destination_ids)


@shared_task(name="webhooks.relay", ignore_result=True)
def relay() -> int:
    """Heal lost fan-outs and start a drain for every destination with due deliveries. Runs every minute.

    The database is the only retry scheduler (no Celery countdowns), so this is what picks up retries and
    deliveries whose lease ran out. Paused and disabled destinations are not dispatched.
    """
    now = timezone.now()
    event_ids = relay_queries.unfanned_event_ids(now)
    for event_id in event_ids:
        fan_out.delay(str(event_id))
    destination_ids = relay_queries.due_destination_ids(now)
    for destination_id in destination_ids:
        drain.delay(str(destination_id))
    return len(event_ids) + len(destination_ids)


@shared_task(name="webhooks.retention")
def retention() -> int:
    """Delete outbound events and deliveries older than ``WEBHOOK_DELIVERY_RETENTION_DAYS``."""
    return retention_service.purge_old_events()


@shared_task(name="webhooks.dispatch_due_summaries")
def dispatch_due_summaries() -> int:
    """Send the operator summaries that are due. Return the number sent."""
    return summaries.dispatch_due_summaries()
