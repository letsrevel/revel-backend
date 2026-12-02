"""Delete old outbound events and their deliveries."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from webhooks.models import OutboundEvent

BATCH_SIZE = 1000
# A weekly summary's dedup row must outlive its period (7 days) while that period is still the latest due,
# or the next beat run sends the summary again. So retention never goes below 8 days.
MIN_RETENTION_DAYS = 8


def purge_old_events() -> int:
    """Delete events older than ``WEBHOOK_DELIVERY_RETENTION_DAYS`` in batches; deliveries go with them (cascade).

    The retention is at least ``MIN_RETENTION_DAYS``, so a summary dedup row outlives its period.

    Batches by id (no ``.iterator()``: PgBouncer, see docs/engineering-notes.md) so each delete is a short statement.

    Returns:
        The number of events deleted.
    """
    cutoff = timezone.now() - timedelta(days=max(settings.WEBHOOK_DELIVERY_RETENTION_DAYS, MIN_RETENTION_DAYS))
    deleted = 0
    while True:
        ids = list(OutboundEvent.objects.filter(created_at__lt=cutoff).values_list("pk", flat=True)[:BATCH_SIZE])
        if not ids:
            return deleted
        OutboundEvent.objects.filter(pk__in=ids).delete()
        deleted += len(ids)
