"""The ``tools/list`` payload stays small and its schemas are built once."""

import json
import typing as t

import pytest
from django.test.utils import override_settings

from mcp_server import tools

#: Compact JSON bytes of ``tools/list`` with every tool visible (measured 149,934 on 2026-12-09; ~5% headroom).
MAX_LIST_BYTES = 157_000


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
    tools._LISTING_SCHEMAS.clear()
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
