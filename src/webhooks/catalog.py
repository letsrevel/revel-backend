"""The catalog of outbound webhook event types, and the envelope and rendering built from it."""

import builtins
import typing as t
from collections.abc import Mapping
from dataclasses import dataclass, field

import pydantic
from django.conf import settings

from webhooks import attendee_names
from webhooks.models import Destination, OutboundEvent
from webhooks.types import Envelope, EnvelopeOrganization, RenderedItem, Renderer


def default_renderer(envelope: Envelope) -> RenderedItem:
    """Render an event with no dedicated renderer: the type as title, the data as ``k: v`` lines."""
    description = "\n".join(f"{key}: {value}" for key, value in envelope["data"].items())
    return RenderedItem(title=envelope["type"], description=description)


@dataclass(frozen=True)
class EventSpec:
    """The definition of one event type."""

    type: str
    scopes: frozenset[Destination.Scope]
    payload_schema: builtins.type[pydantic.BaseModel]
    renderers: Mapping[str, Renderer] = field(default_factory=dict)
    pii_fields: frozenset[str] = frozenset()
    internal_fields: frozenset[str] = frozenset()  # Payload keys that no destination ever receives.
    schema_version: int = 1


CATALOG: dict[str, EventSpec] = {}


def register(spec: EventSpec) -> None:
    """Add a spec to the catalog. Raise ``ValueError`` when the type exists."""
    if spec.type in CATALOG:
        raise ValueError(f"webhook event type already registered: {spec.type}")
    CATALOG[spec.type] = spec


def get_spec(type: str) -> EventSpec:
    """Return the spec for an event type. Raise ``ValueError`` when the type is unknown."""
    try:
        return CATALOG[type]
    except KeyError:
        raise ValueError("unknown webhook event type") from None


def build_envelope(event: OutboundEvent, destination: Destination) -> Envelope:
    """Build the envelope for one event and one destination.

    Internal fields never go out. PII fields stay out unless allowed.

    An operator destination keeps PII fields when it sets ``include_pii``. An organization destination keeps them
    only when ``attendee_names.may_share_attendee_name`` allows it.
    """
    spec = get_spec(event.type)
    data = {key: value for key, value in event.payload.items() if key not in spec.internal_fields}
    if destination.scope == Destination.Scope.ORGANIZATION:
        keep_pii = attendee_names.may_share_attendee_name(destination, event.payload)
    else:
        keep_pii = destination.include_pii
    if not keep_pii:
        data = {key: value for key, value in data.items() if key not in spec.pii_fields}
    organization: EnvelopeOrganization | None = None
    if event.organization is not None:
        organization = {
            "id": str(event.organization.id),
            "slug": event.organization.slug,
            "name": event.organization.name,
        }
    return {
        "id": str(event.id),
        "type": event.type,
        "schema_version": spec.schema_version,
        "created_at": event.created_at.isoformat(),
        "livemode": settings.DEPLOYMENT_ENVIRONMENT == "production",
        "organization": organization,
        "data": data,
    }


def render(event: OutboundEvent, destination: Destination) -> RenderedItem:
    """Render an event for the destination's provider."""
    spec = get_spec(event.type)
    envelope = build_envelope(event, destination)
    if destination.provider == Destination.Provider.GENERIC:
        # The generic provider sends the envelope as JSON. It needs no chat rendering.
        return RenderedItem(title=envelope["type"], description="", envelope=envelope)
    renderer = spec.renderers.get(destination.provider, default_renderer)
    return renderer(envelope)


class TestPingPayload(pydantic.BaseModel):
    """Payload of the ``test.ping`` event."""

    __test__: t.ClassVar[bool] = False

    message: str = "Test notification from Revel"


def _render_test_ping(envelope: Envelope) -> RenderedItem:
    return RenderedItem(title="Revel test notification", description=str(envelope["data"].get("message", "")))


register(
    EventSpec(
        type="test.ping",
        scopes=frozenset({Destination.Scope.OPERATOR, Destination.Scope.ORGANIZATION}),
        payload_schema=TestPingPayload,
        renderers={
            Destination.Provider.DISCORD: _render_test_ping,
            Destination.Provider.PUSHOVER: _render_test_ping,
            Destination.Provider.SLACK: _render_test_ping,
        },
    )
)
