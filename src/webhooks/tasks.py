"""Celery entry points for the webhooks app. Every task pins ``name=`` and returns an int."""

from uuid import UUID

from celery import shared_task

from webhooks.service import delivery, fanout


@shared_task(name="webhooks.drain")
def drain(destination_id: str) -> int:
    """Send the due deliveries of one destination. Return the number handled."""
    return delivery.drain_destination(UUID(destination_id))


@shared_task(name="webhooks.fan_out", ignore_result=False)
def fan_out(event_id: str) -> int:
    """Fan one event out, then start a drain for each destination that got a delivery."""
    destination_ids = fanout.fan_out(event_id)
    for destination_id in destination_ids:
        drain.delay(str(destination_id))
    return len(destination_ids)
