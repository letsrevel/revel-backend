"""Fan an outbox event out to one delivery per matching destination."""

from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from webhooks.catalog import CATALOG
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service.destinations import exclude_switched_off_providers

logger = structlog.get_logger(__name__)


def fan_out(event_id: UUID | str) -> list[UUID]:
    """Create the deliveries for an event. Return the ids of the destinations that got new deliveries.

    Runs once per event: a second call finds ``fanned_out_at`` set and returns an empty list. A destination
    created after the fan-out never gets the event. An event whose type this worker does not know stays unfanned.
    """
    with transaction.atomic():
        event = OutboundEvent.objects.select_for_update().filter(pk=event_id).first()
        if event is None or event.fanned_out_at is not None:
            return []
        if event.type not in CATALOG:
            # A worker older than the emitter (rolling deploy): leave the event unfanned for the relay to retry
            # on an upgraded worker. A relay of the same release skips the type, so it stays until retention.
            logger.warning("webhooks_fan_out_unknown_type", type=event.type)
            return []
        destination_ids = _matching_destination_ids(event)
        Delivery.objects.bulk_create(
            [Delivery(event=event, destination_id=dest_id) for dest_id in destination_ids],
            ignore_conflicts=True,
        )
        OutboundEvent.objects.filter(pk=event.pk).update(fanned_out_at=timezone.now())
    return destination_ids


def _matching_destination_ids(event: OutboundEvent) -> list[UUID]:
    """Return the ids of the enabled destinations that subscribe to the event and are in scope."""
    spec = CATALOG[event.type]
    destinations = Destination.objects.filter(enabled=True, event_types__contains=[event.type])
    destinations = exclude_switched_off_providers(destinations)
    if Destination.Scope.OPERATOR in spec.scopes:
        scope_filter = destinations.filter(scope=Destination.Scope.OPERATOR)
    else:
        scope_filter = destinations.none()
    if (
        settings.WEBHOOKS_ORG_ENABLED
        and Destination.Scope.ORGANIZATION in spec.scopes
        and event.organization_id is not None
    ):
        scope_filter = scope_filter | destinations.filter(
            scope=Destination.Scope.ORGANIZATION, organization_id=event.organization_id
        )
    return list(dict.fromkeys(scope_filter.values_list("pk", flat=True)))
