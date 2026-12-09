"""The ``tools/list`` payload stays small and its schemas are built once."""

import json
import typing as t
from unittest import mock

import pytest
from django.test.utils import override_settings

from mcp_server import tools

#: Compact JSON bytes of ``tools/list`` with every tool visible (measured 150,644 on 2026-12-09; ~5% headroom).
MAX_LIST_BYTES = 158_000


def _titles(node: t.Any, in_names: bool = False) -> list[str]:
    """Every ``title`` keyword value (not property names) in a schema."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "title" and not in_names and isinstance(value, str):
                found.append(value)
            else:
                found += _titles(value, key in {"properties", "$defs"} and not in_names)
    elif isinstance(node, list):
        for item in node:
            found += _titles(item)
    return found


@pytest.mark.django_db
def test_warm_builds_every_schema_without_queries(django_assert_num_queries: t.Any) -> None:
    # Clear every layer, so the OpenAPI build (the slow part at start-up) runs inside the zero-query block.
    tools._LISTING_SCHEMAS.clear()
    tools._openapi.cache_clear()
    tools._operations.cache_clear()
    tools._spec.cache_clear()
    with django_assert_num_queries(0):
        tools.warm()
    assert set(tools._LISTING_SCHEMAS) == {tool.name for tool in tools.TOOLS}


@override_settings(MCP_WRITE_TOOLS=True)
def test_tools_list_is_compact() -> None:
    listing = {"tools": [tool.listing() for tool in tools.visible_tools()]}
    size = len(json.dumps(listing, separators=(",", ":")))
    assert size <= MAX_LIST_BYTES, f"tools/list grew to {size} bytes"


@override_settings(MCP_WRITE_TOOLS=True)
def test_no_title_keywords_but_property_names_stay() -> None:
    for tool in tools.visible_tools():
        assert _titles(tool.listing()["inputSchema"]) == [], tool.name
    assert "title" in tools.BY_NAME["create_announcement"].listing()["inputSchema"]["properties"]


def test_strip_titles_keeps_a_property_named_title() -> None:
    schema = {
        "title": "X",
        "properties": {"title": {"title": "Title", "type": "string"}},
        "$defs": {"title": {"title": "T"}},
    }
    assert tools._strip_titles(schema) == {"properties": {"title": {"type": "string"}}, "$defs": {"title": {}}}


@pytest.mark.parametrize("enabled", [True, False])
def test_warm_if_enabled_follows_the_mcp_switch(enabled: bool) -> None:
    with override_settings(MCP_ENABLED=enabled), mock.patch.object(tools, "warm") as warm:
        tools.warm_if_enabled()
    assert warm.called is enabled


def _unit_fields(node: t.Any, in_names: bool = False) -> list[tuple[str, dict[str, t.Any]]]:
    """Every ``(name, schema)`` property whose name ends in ``_minutes`` or ``_hours``, at any depth."""
    found: list[tuple[str, dict[str, t.Any]]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if in_names and key.endswith(("_minutes", "_hours")) and isinstance(value, dict):
                found.append((key, value))
            found += _unit_fields(value, key == "properties" and not in_names)
    elif isinstance(node, list):
        for item in node:
            found += _unit_fields(item)
    return found


@override_settings(MCP_WRITE_TOOLS=True)
def test_minute_and_hour_inputs_state_their_unit_with_an_example() -> None:
    """Revel-frontend#1403: a model read 3 as 3 hours in a minutes field. Every such input says its unit."""
    seen: set[str] = set()
    for tool in tools.visible_tools():
        for name, schema in _unit_fields(tool.listing()["inputSchema"]):
            unit = "minutes" if name.endswith("_minutes") else "hours"
            description = schema.get("description", "")
            assert unit in description.lower() and "=" in description, (tool.name, name, description)
            seen.add(name)
    assert {"offset_minutes", "duration_minutes", "cancellation_deadline_hours", "schedule_offset_minutes"} <= seen


def _duration_fields(node: t.Any, in_names: bool = False) -> list[tuple[str, dict[str, t.Any]]]:
    """Every ``(name, schema)`` property whose schema (or its non-null ``anyOf`` member) is a duration."""
    found: list[tuple[str, dict[str, t.Any]]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if in_names and isinstance(value, dict):
                members = [value, *value.get("anyOf", [])]
                if any(isinstance(m, dict) and m.get("format") == "duration" for m in members):
                    found.append((key, value))
            found += _duration_fields(value, key == "properties" and not in_names)
    elif isinstance(node, list):
        for item in node:
            found += _duration_fields(item)
    return found


@override_settings(MCP_WRITE_TOOLS=True)
def test_duration_inputs_name_the_format_their_schema_allows() -> None:
    """A duration input says how to write it, in a form its advertised schema allows.

    A schema with an integer branch takes seconds (the create route parses only seconds); a string-only schema
    takes an ISO 8601 duration string. Some hosts validate arguments against the schema before the call.
    """
    seen: set[str] = set()
    for tool in tools.visible_tools():
        for name, schema in _duration_fields(tool.listing()["inputSchema"]):
            description = schema.get("description", "")
            takes_int = any(m.get("type") == "integer" for m in [schema, *schema.get("anyOf", [])])
            expected = "seconds" if takes_int else "ISO 8601 duration string"
            assert expected in description, (tool.name, name, description)
            seen.add(name)
    assert {"check_in_opens_offset", "check_in_closes_offset", "max_submission_age", "can_retake_after"} <= seen
