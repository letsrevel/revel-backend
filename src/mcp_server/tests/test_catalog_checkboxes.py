"""MCP event and tier tools take the checkboxes (#2071); list tools never carry them."""

import json
import typing as t

import pytest

from mcp_server import budget, tools
from mcp_server.tests.catalog_world import World, ok

pytestmark = pytest.mark.django_db

WRITE_TOOLS = (
    "create_event",
    "update_event",
    "create_ticket_tier",
    "update_ticket_tier",
    "update_series_template",
)


@pytest.mark.parametrize("name", WRITE_TOOLS)
def test_write_tools_offer_optional_checkboxes(name: str) -> None:
    schema = tools.BY_NAME[name].listing()["inputSchema"]
    assert "checkboxes" in schema["properties"]
    assert "checkboxes" not in schema.get("required", [])
    assert "Checkbox" in schema["$defs"]


def test_long_texts_round_trip_and_fit_the_output_budget(world: World) -> None:
    boxes = [{"text": f"{i} " + "word " * 1990, "required": True} for i in range(3)]
    updated = ok(world.mcp, "update_event", {"event_id": world.event, "checkboxes": boxes, "description": "d " * 8000})

    assert len(updated["checkboxes"]) == 3
    assert updated["output_truncated"] is True
    assert len(json.dumps(updated)) <= budget.MAX_CHARS
    listed: dict[str, t.Any] = ok(world.mcp, "list_my_events", {})
    assert "checkboxes" not in json.dumps(listed)


def test_tier_tools_set_and_show_them(world: World) -> None:
    ids = {"event_id": world.event, "tier_id": world.tier}
    updated = ok(world.mcp, "update_ticket_tier", {**ids, "checkboxes": [{"text": "I agree."}], "sales_paused": True})

    assert [box["text"] for box in updated["checkboxes"]] == ["I agree."]
