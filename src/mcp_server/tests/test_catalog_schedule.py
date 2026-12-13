"""MCP `update_event_schedule` (#1846): `sessions` is required; `[]` clears."""

import pytest

from events.models import Event
from mcp_server.tests.catalog_world import World, ok

pytestmark = pytest.mark.django_db

SESSIONS = [{"title": "Arrival", "offset_minutes": 0}]


def test_schedule_tool_refuses_a_call_without_sessions(world: World) -> None:
    ok(world.mcp, "update_event_schedule", {"event_id": world.event, "sessions": SESSIONS})
    result = world.mcp.call("update_event_schedule", {"event_id": world.event})
    assert result["isError"] is True and result["structuredContent"]["status"] == 422
    assert len(Event.objects.get(pk=world.event).schedule) == 1


def test_schedule_tool_clears_with_empty_sessions(world: World) -> None:
    ok(world.mcp, "update_event_schedule", {"event_id": world.event, "sessions": SESSIONS})
    ok(world.mcp, "update_event_schedule", {"event_id": world.event, "sessions": []})
    assert Event.objects.get(pk=world.event).schedule == []
