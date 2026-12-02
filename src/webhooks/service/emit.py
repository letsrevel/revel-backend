"""Write an event to the outbox and schedule its fan-out."""

import typing as t
from collections.abc import Mapping

import pydantic

from common.utils import on_commit_independent
from events.models import Organization
from events.suppression import is_outbound_events_suppressed
from webhooks import tasks
from webhooks.catalog import get_spec
from webhooks.models import Destination, OutboundEvent


def emit(
    type: str,
    organization: Organization | None,
    payload: pydantic.BaseModel | Mapping[str, t.Any],
    dedup_key: str,
) -> OutboundEvent | None:
    """Record an outbound event in the caller's transaction and fan it out after commit.

    Args:
        type: A registered event type.
        organization: The organization the event belongs to. Required unless the type allows operator scope.
        payload: A mapping, or an instance of the type's payload schema.
        dedup_key: A unique key. A second call with the same key does nothing.

    Returns:
        The new event, or None when the emit was suppressed or the key already exists.

    Raises:
        ValueError: Unknown type, a missing organization, or a ``dedup_key`` that is too long.
        TypeError: The payload is a model of the wrong class.
        pydantic.ValidationError: The payload does not match the schema.
    """
    spec = get_spec(type)
    if isinstance(payload, pydantic.BaseModel):
        if not isinstance(payload, spec.payload_schema):
            raise TypeError(f"payload must be a {spec.payload_schema.__name__}")
        model = payload
    else:
        model = spec.payload_schema.model_validate(payload)
    if organization is None and Destination.Scope.OPERATOR not in spec.scopes:
        raise ValueError("organization is required for this event type")
    max_key = OutboundEvent._meta.get_field("dedup_key").max_length
    if max_key is not None and len(dedup_key) > max_key:
        raise ValueError(f"dedup_key is longer than {max_key} characters")
    if is_outbound_events_suppressed():
        return None

    event = OutboundEvent(
        type=type,
        organization=organization,
        payload=model.model_dump(mode="json"),
        dedup_key=dedup_key,
    )
    # bulk_create(ignore_conflicts) never raises IntegrityError, so the caller's transaction stays usable.
    OutboundEvent.objects.bulk_create([event], ignore_conflicts=True)
    if not OutboundEvent.objects.filter(pk=event.pk).exists():
        return None

    event_id = str(event.pk)

    def dispatch_fan_out() -> None:
        tasks.fan_out.delay(event_id)

    on_commit_independent(dispatch_fan_out, "webhooks_fan_out_dispatch_failed", event_id=event_id)
    return event
