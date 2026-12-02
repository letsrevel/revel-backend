"""Tests for the milestone and fee operator events and migration 0004 (#1681)."""

import importlib
import typing as t
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization
from webhooks import catalog_operator as co
from webhooks.catalog import get_spec, render
from webhooks.models import Destination, OutboundEvent
from webhooks.service.operator_events import (
    emit_fee_collected,
    emit_first_event_published,
    emit_stripe_status_changed,
)

pytestmark = pytest.mark.django_db

migration = importlib.import_module("webhooks.migrations.0004_subscribe_operator_fee_events")
PUSHOVER = Destination.Provider.PUSHOVER
DISCORD = Destination.Provider.DISCORD


@pytest.fixture(autouse=True)
def fan_out() -> t.Iterator[MagicMock]:
    """Stop the fan-out task from running. The tests read the outbox rows."""
    with patch("webhooks.tasks.fan_out.delay") as m:
        yield m


def _render(provider: str, type_: str, payload: dict[str, t.Any]) -> tuple[str, str]:
    dest = Destination(scope=Destination.Scope.OPERATOR, provider=provider, name="d", event_types=[])
    item = render(OutboundEvent(type=type_, payload=payload, dedup_key="k", created_at=timezone.now()), dest)
    return item.title, item.description


# --- catalog -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "type_",
    [co.ORGANIZATION_FIRST_EVENT_PUBLISHED, co.ORGANIZATION_STRIPE_CONNECTED, co.ORGANIZATION_STRIPE_DISCONNECTED]
    + [co.PLATFORM_FEE_COLLECTED],
)
def test_types_are_registered_operator_and_subscribable(type_: str) -> None:
    assert get_spec(type_).scopes == co.OPERATOR
    assert type_ in co.SUBSCRIBABLE_OPERATOR_TYPES
    assert not get_spec(type_).pii_fields


ORG = {"organization_id": "o", "organization_name": "Acme", "organization_slug": "acme"}


def test_render_first_event() -> None:
    payload = {**ORG, "event_id": "e", "event_name": "Launch"}
    assert _render(PUSHOVER, co.ORGANIZATION_FIRST_EVENT_PUBLISHED, payload) == (
        "First event published",
        "Acme published its first event: Launch",
    )
    assert "**Acme**" in _render(DISCORD, co.ORGANIZATION_FIRST_EVENT_PUBLISHED, payload)[1]


def test_render_stripe_connected_first_and_again() -> None:
    first = {**ORG, "source": "webhook", "first": True}
    again = {**ORG, "source": "webhook", "first": False}
    for provider in (PUSHOVER, DISCORD):
        assert "for the first time" in _render(provider, co.ORGANIZATION_STRIPE_CONNECTED, first)[1]
        assert "for the first time" not in _render(provider, co.ORGANIZATION_STRIPE_CONNECTED, again)[1]


def test_render_stripe_disconnected() -> None:
    payload = {**ORG, "source": "verify"}
    for provider in (PUSHOVER, DISCORD):
        title, text = _render(provider, co.ORGANIZATION_STRIPE_DISCONNECTED, payload)
        assert title == "Stripe disconnected"
        assert "Acme" in text


def test_render_fee() -> None:
    payload = {
        **ORG,
        "source": "checkout",
        "reference": "cs_1",
        "amounts": [{"currency": "EUR", "amount": "12.34"}, {"currency": "USD", "amount": "5.00"}],
    }
    assert _render(PUSHOVER, co.PLATFORM_FEE_COLLECTED, payload) == (
        "Fee collected",
        "Fee collected: 12.34 EUR + 5.00 USD from Acme (checkout)",
    )
    assert _render(DISCORD, co.PLATFORM_FEE_COLLECTED, payload)[1].endswith("(checkout)")


# --- emitters ----------------------------------------------------------------------------------------------------


def test_first_event_published_dedups_per_organization(organization: Organization) -> None:
    events = [
        Event.objects.create(
            organization=organization,
            name=f"E{i}",
            slug=f"e{i}",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            start=timezone.now(),
            status="open",
        )
        for i in range(2)
    ]
    emit_first_event_published(events[0])
    emit_first_event_published(events[1])

    row = OutboundEvent.objects.get(type=co.ORGANIZATION_FIRST_EVENT_PUBLISHED)
    assert row.dedup_key == f"organization.first_event_published:{organization.id}"
    assert row.organization is None
    assert row.payload["event_id"] == str(events[0].id)
    assert row.payload["organization_slug"] == organization.slug


def test_stripe_connected_and_disconnected(organization: Organization) -> None:
    emit_stripe_status_changed(organization, connected=True, first=True, source="webhook", ref="evt_1")
    emit_stripe_status_changed(organization, connected=True, first=True, source="webhook", ref="evt_1")
    emit_stripe_status_changed(organization, connected=False, first=False, source="verify", ref="evt_2")

    connected = OutboundEvent.objects.get(type=co.ORGANIZATION_STRIPE_CONNECTED)
    assert connected.dedup_key == f"organization.stripe_connected:{organization.pk}:evt_1"
    assert connected.payload["first"] is True
    assert connected.payload["source"] == "webhook"
    disconnected = OutboundEvent.objects.get(type=co.ORGANIZATION_STRIPE_DISCONNECTED)
    assert disconnected.dedup_key == f"organization.stripe_disconnected:{organization.pk}:evt_2"
    assert "first" not in disconnected.payload


def test_fee_collected_two_currencies_sorted_and_zero_skipped(organization: Organization) -> None:
    emit_fee_collected(
        organization,
        source="checkout",
        reference="cs_1",
        amounts={"USD": Decimal("5.00"), "EUR": Decimal("12.34"), "GBP": Decimal("0"), "CHF": Decimal("-1")},
    )
    emit_fee_collected(organization, source="checkout", reference="cs_1", amounts={"EUR": Decimal("1")})

    row = OutboundEvent.objects.get(type=co.PLATFORM_FEE_COLLECTED)
    assert row.dedup_key == "fee:session:cs_1"
    assert row.payload["amounts"] == [
        {"currency": "EUR", "amount": "12.34"},
        {"currency": "USD", "amount": "5.00"},
    ]
    assert row.payload["source"] == "checkout"


def test_fee_collected_membership_key_and_nothing_to_emit(organization: Organization) -> None:
    emit_fee_collected(organization, source="membership", reference="in_1", amounts={"EUR": Decimal("0")})
    assert not OutboundEvent.objects.filter(type=co.PLATFORM_FEE_COLLECTED).exists()
    emit_fee_collected(organization, source="membership", reference="in_1", amounts={"EUR": Decimal("2")})
    assert OutboundEvent.objects.get(type=co.PLATFORM_FEE_COLLECTED).dedup_key == "fee:invoice:in_1"


# --- migration 0004 ----------------------------------------------------------------------------------------------


def _apps() -> Apps:
    return MigrationExecutor(connection).loader.project_state(("webhooks", "0004_subscribe_operator_fee_events")).apps


def _dest(scope: str, organization: Organization | None, types: list[str]) -> Destination:
    dest = Destination(
        scope=scope,
        organization=organization,
        provider=DISCORD,
        name=f"d{Destination.objects.count()}",
        event_types=types,
    )
    dest.set_credentials({"url": "https://discord.com/api/webhooks/1/tok"})
    dest.save()
    return dest


def test_migration_adds_type_to_operator_destinations_only(organization: Organization, user: RevelUser) -> None:
    operator = _dest(Destination.Scope.OPERATOR, None, ["user.registered"])
    already = _dest(Destination.Scope.OPERATOR, None, ["platform.fee_collected"])
    org_scope = _dest(Destination.Scope.ORGANIZATION, organization, ["user.registered"])

    migration.add_fee_type(_apps(), None)
    migration.add_fee_type(_apps(), None)  # idempotent

    for dest in (operator, already, org_scope):
        dest.refresh_from_db()
    assert operator.event_types == ["user.registered", "platform.fee_collected"]
    assert already.event_types == ["platform.fee_collected"]
    assert org_scope.event_types == ["user.registered"]

    migration.remove_fee_type(_apps(), None)
    operator.refresh_from_db()
    assert operator.event_types == ["user.registered"]
