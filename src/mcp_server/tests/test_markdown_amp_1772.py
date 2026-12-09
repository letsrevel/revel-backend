"""#1772: a description written through MCP comes back as typed."""

import pytest

from mcp_server.tests.catalog_world import World, ok

pytestmark = pytest.mark.django_db


def test_description_round_trips_as_typed(world: World) -> None:
    text = "Tom & Jerry < x > y"
    ok(world.mcp, "update_event", {"event_id": world.event, "description": text})
    event = ok(world.mcp, "get_event", {"event_id": world.event})
    assert event["description"] == text
