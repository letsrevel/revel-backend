"""Delete old outbound events and their deliveries."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from webhooks.models import OutboundEvent

BATCH_SIZE = 1000


def purge_old_events() -> int:
    """Delete events older than ``WEBHOOK_DELIVERY_RETENTION_DAYS`` in batches; deliveries go with them (cascade).

    Batches by id (no ``.iterator()``: PgBouncer, see docs/engineering-notes.md) so each delete is a short statement.

    Returns:
        The number of events deleted.
    """
    cutoff = timezone.now() - timedelta(days=settings.WEBHOOK_DELIVERY_RETENTION_DAYS)
    deleted = 0
    while True:
        ids = list(OutboundEvent.objects.filter(created_at__lt=cutoff).values_list("pk", flat=True)[:BATCH_SIZE])
        if not ids:
            return deleted
        OutboundEvent.objects.filter(pk__in=ids).delete()
        deleted += len(ids)
