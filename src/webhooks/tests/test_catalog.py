"""Tests for the webhook event catalog, envelope and rendering."""

import typing as t

import pydantic
import pytest
from django.test import override_settings

from events.models import Organization
from webhooks import catalog
from webhooks.catalog import EventSpec, build_envelope, get_spec, register, render
from webhooks.models import Destination, OutboundEvent
from webhooks.types import Envelope, RenderedItem

pytestmark = pytest.mark.django_db


class _Payload(pydantic.BaseModel):
    name: str
    email: str


@pytest.fixture
def temp_spec() -> t.Iterator[EventSpec]:
    """Register a temporary spec with a PII field and remove it afterwards."""
    spec = EventSpec(
        type="test.temp",
        scopes=frozenset({Destination.Scope.OPERATOR}),
        payload_schema=_Payload,
        pii_fields=frozenset({"email"}),
        renderers={Destination.Provider.DISCORD: lambda env: RenderedItem(title="D", description=str(env["data"]))},
    )
    register(spec)
    yield spec
    del catalog.CATALOG[spec.type]


def _destination(provider: str = Destination.Provider.DISCORD, include_pii: bool = False) -> Destination:
    return Destination(scope=Destination.Scope.OPERATOR, provider=provider, name="d", include_pii=include_pii)


def test_register_duplicate_raises() -> None:
    """Registering an existing type raises."""
    with pytest.raises(ValueError, match="already registered"):
        register(get_spec("test.ping"))


def test_get_spec_unknown_raises() -> None:
    """An unknown type raises a ValueError."""
    with pytest.raises(ValueError, match="unknown webhook event type"):
        get_spec("nope.nope")


def test_envelope_shape_operator_event(settings: t.Any) -> None:
    """An operator event has every key and a null organization. livemode follows the environment."""
    event = OutboundEvent.objects.create(type="test.ping", payload={"message": "hi"}, dedup_key="k1")
    settings.DEPLOYMENT_ENVIRONMENT = "production"
    env = build_envelope(event, _destination())
    assert set(env) == {"id", "type", "schema_version", "created_at", "livemode", "organization", "data"}
    assert env["id"] == str(event.id)
    assert env["type"] == "test.ping"
    assert env["schema_version"] == 1
    assert env["created_at"] == event.created_at.isoformat()
    assert env["livemode"] is True
    assert env["organization"] is None
    assert env["data"] == {"message": "hi"}
    with override_settings(DEPLOYMENT_ENVIRONMENT="demo"):
        assert build_envelope(event, _destination())["livemode"] is False


def test_envelope_organization_block(organization: Organization) -> None:
    """An organization event carries the organization id, slug and name."""
    event = OutboundEvent.objects.create(
        type="test.ping", organization=organization, payload={"message": "hi"}, dedup_key="k2"
    )
    env = build_envelope(event, _destination())
    assert env["organization"] == {"id": str(organization.id), "slug": "test-org", "name": "Test Organization"}


def test_pii_stripped_unless_include_pii(temp_spec: EventSpec) -> None:
    """PII fields are removed unless the destination opts in."""
    event = OutboundEvent.objects.create(type=temp_spec.type, payload={"name": "n", "email": "e@x.io"}, dedup_key="k3")
    assert build_envelope(event, _destination())["data"] == {"name": "n"}
    assert build_envelope(event, _destination(include_pii=True))["data"] == {"name": "n", "email": "e@x.io"}


def test_render_uses_provider_renderer_and_default(temp_spec: EventSpec) -> None:
    """A provider with a renderer uses it. A provider without one gets the default renderer."""
    event = OutboundEvent.objects.create(type=temp_spec.type, payload={"name": "n", "email": "e@x.io"}, dedup_key="k4")
    assert render(event, _destination(Destination.Provider.DISCORD)).title == "D"
    item = render(event, _destination(Destination.Provider.PUSHOVER))
    assert item == RenderedItem(title="test.temp", description="name: n")


def test_ping_renderer() -> None:
    """test.ping renders the message for each chat provider. The generic provider gets the envelope."""
    event = OutboundEvent.objects.create(type="test.ping", payload={"message": "yo"}, dedup_key="k5")
    for provider in set(Destination.Provider) - {Destination.Provider.GENERIC}:
        item = render(event, _destination(provider))
        assert (item.title, item.description) == ("Revel test notification", "yo")
    generic = render(event, _destination(Destination.Provider.GENERIC))
    assert generic.envelope is not None
    assert (generic.envelope["type"], generic.envelope["data"]) == ("test.ping", {"message": "yo"})


def test_default_renderer_lines() -> None:
    """The default renderer prints one k: v line per field."""
    env: Envelope = {
        "id": "1",
        "type": "x.y",
        "schema_version": 1,
        "created_at": "",
        "livemode": False,
        "organization": None,
        "data": {"a": 1, "b": "two"},
    }
    assert catalog.default_renderer(env) == RenderedItem(title="x.y", description="a: 1\nb: two")
