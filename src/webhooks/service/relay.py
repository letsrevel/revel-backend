"""Queries for the relay task: what needs a drain, and what needs a fan-out."""

from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db.models import Q

from webhooks.catalog import CATALOG
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service.destinations import exclude_switched_off_providers

# ponytail: at most 500 ids per relay run, the next run takes the rest. Upgrade path: page through them.
RELAY_LIMIT = 500
UNFANNED_GRACE = timedelta(seconds=120)


def due_destination_ids(now: datetime) -> list[UUID]:
    """Return the enabled, unpaused destinations that have due deliveries.

    While ``WEBHOOKS_ORG_ENABLED`` is off, organization destinations are left out.
    While ``WEBHOOKS_GENERIC_ENABLED`` is off, generic destinations are left out.
    """
    deliveries = Delivery.objects.filter(
        status__in=[Delivery.Status.PENDING, Delivery.Status.SENDING],
        next_attempt_at__lte=now,
        destination__enabled=True,
    )
    if not settings.WEBHOOKS_ORG_ENABLED:
        deliveries = deliveries.exclude(destination__scope=Destination.Scope.ORGANIZATION)
    deliveries = exclude_switched_off_providers(deliveries, field="destination__provider")
    return list(
        deliveries.filter(Q(destination__paused_until__isnull=True) | Q(destination__paused_until__lte=now))
        .values_list("destination_id", flat=True)
        .distinct()[:RELAY_LIMIT]
    )


def unfanned_event_ids(now: datetime, grace: timedelta = UNFANNED_GRACE) -> list[UUID]:
    """Return the events that were not fanned out within the grace period.

    Only types this worker knows: an event of a newer type waits for an upgraded relay, and old events of an
    unknown type can never fill the page and starve the healing of known ones.
    """
    return list(
        OutboundEvent.objects.filter(fanned_out_at__isnull=True, created_at__lte=now - grace, type__in=list(CATALOG))
        .order_by("created_at")
        .values_list("id", flat=True)[:RELAY_LIMIT]
    )
