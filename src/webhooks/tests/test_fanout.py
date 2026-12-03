"""Tests for fan_out() and the fan-out and drain tasks."""

import typing as t
from unittest.mock import MagicMock

import pytest

from events.models import Organization
from webhooks import tasks
from webhooks.catalog import CATALOG
from webhooks.models import Delivery, Destination, OutboundEvent
from webhooks.service.fanout import fan_out

pytestmark = pytest.mark.django_db


def _dest(scope: str, organization: Organization | None = None, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {"event_types": ["test.ping"], "name": "d", "provider": Destination.Provider.DISCORD}
    fields.update(kwargs)
    dest = Destination(scope=scope, organization=organization, **fields)
    dest.set_credentials({"url": "https://discord.com/api/webhooks/1/x"})
    dest.save()
    return dest


@pytest.fixture(autouse=True)
def _org_enabled(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True


@pytest.fixture
def other_org(organization: Organization) -> Organization:
    """A second organization with its own owner."""
    return Organization.objects.create(name="Other", slug="other-org", owner=organization.owner)


def _event(organization: Organization | None, key: str = "e1", type: str = "test.ping") -> OutboundEvent:
    return OutboundEvent.objects.create(type=type, organization=organization, payload={}, dedup_key=key)


def test_matches_only_the_right_destinations(organization: Organization, other_org: Organization) -> None:
    """Operator and same-org destinations match. Other-org, disabled and unsubscribed ones do not."""
    operator = _dest(Destination.Scope.OPERATOR)
    same_org = _dest(Destination.Scope.ORGANIZATION, organization)
    _dest(Destination.Scope.ORGANIZATION, other_org)
    _dest(Destination.Scope.OPERATOR, enabled=False)
    _dest(Destination.Scope.OPERATOR, event_types=["other.type"])
    event = _event(organization)

    result = fan_out(event.id)

    assert set(result) == {operator.id, same_org.id}
    assert set(Delivery.objects.filter(event=event).values_list("destination_id", flat=True)) == {
        operator.id,
        same_org.id,
    }
    event.refresh_from_db()
    assert event.fanned_out_at is not None


def test_org_destinations_get_nothing_while_the_flag_is_off(organization: Organization, settings: t.Any) -> None:
    """With WEBHOOKS_ORG_ENABLED off the operator destination still gets the event; the organization one does not."""
    operator = _dest(Destination.Scope.OPERATOR)
    same_org = _dest(Destination.Scope.ORGANIZATION, organization)
    settings.WEBHOOKS_ORG_ENABLED = False
    assert fan_out(_event(organization, "off").id) == [operator.id]
    settings.WEBHOOKS_ORG_ENABLED = True
    assert set(fan_out(_event(organization, "on").id)) == {operator.id, same_org.id}


def test_operator_event_skips_organization_destinations(organization: Organization) -> None:
    """An event without an organization reaches only operator destinations."""
    operator = _dest(Destination.Scope.OPERATOR)
    _dest(Destination.Scope.ORGANIZATION, organization)
    assert fan_out(_event(None).id) == [operator.id]


def test_idempotent(organization: Organization) -> None:
    """A second call returns nothing and adds no rows. A destination created later gets nothing."""
    _dest(Destination.Scope.OPERATOR)
    event = _event(organization)
    assert len(fan_out(str(event.id))) == 1
    late = _dest(Destination.Scope.OPERATOR)
    assert fan_out(event.id) == []
    assert Delivery.objects.count() == 1
    assert not Delivery.objects.filter(destination=late).exists()


def test_zero_matches_sets_fanned_out_at(organization: Organization) -> None:
    """The event is marked fanned out even when nothing matched."""
    event = _event(organization)
    assert fan_out(event.id) == []
    event.refresh_from_db()
    assert event.fanned_out_at is not None


def test_unknown_event_or_type(monkeypatch: pytest.MonkeyPatch, organization: Organization) -> None:
    """A missing event returns nothing. An unknown type stays unfanned, so an upgraded worker fans it out later."""
    import uuid

    assert fan_out(uuid.uuid4()) == []
    dest = _dest(Destination.Scope.OPERATOR, event_types=["new.type"])
    event = _event(organization, key="u", type="new.type")
    assert fan_out(event.id) == []
    assert not Delivery.objects.exists()
    event.refresh_from_db()
    assert event.fanned_out_at is None

    monkeypatch.setitem(CATALOG, "new.type", CATALOG["test.ping"])  # The worker now knows the type.
    assert fan_out(event.id) == [dest.id]
    event.refresh_from_db()
    assert event.fanned_out_at is not None


def test_task_dispatches_one_drain_per_destination(monkeypatch: pytest.MonkeyPatch, organization: Organization) -> None:
    """The fan_out task returns a count and starts one drain per destination with a string id."""
    a = _dest(Destination.Scope.OPERATOR)
    b = _dest(Destination.Scope.ORGANIZATION, organization)
    drain_delay = MagicMock()
    monkeypatch.setattr(tasks.drain, "delay", drain_delay)
    event = _event(organization)

    assert tasks.fan_out(str(event.id)) == 2

    assert {c.args[0] for c in drain_delay.call_args_list} == {str(a.id), str(b.id)}
    assert drain_delay.call_count == 2


def test_task_names() -> None:
    """Task names start with webhooks."""
    assert tasks.fan_out.name == "webhooks.fan_out"
    assert tasks.drain.name == "webhooks.drain"
