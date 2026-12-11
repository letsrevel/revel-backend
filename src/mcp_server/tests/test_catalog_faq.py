"""MCP FAQ tools (#1801): full-list replace, sanitized answers, and the `version` guard."""

import typing as t

import pytest

from events.models import Event, EventSeries, Organization
from mcp_server.tests.catalog_world import World, ok

pytestmark = pytest.mark.django_db

ENTRIES = [
    {"question": "Is there parking?", "answer": "Yes. <script>alert(1)</script>**Free**."},
    {"question": "Dress code?", "answer": "None."},
]


def _cases(world: World) -> list[tuple[str, dict[str, t.Any], t.Callable[[], list[dict[str, str]]]]]:
    return [
        ("update_event_faq", {"event_id": world.event}, lambda: Event.objects.get(pk=world.event).faq),
        ("update_series_faq", {"series_id": world.series}, lambda: EventSeries.objects.get(pk=world.series).faq),
        ("update_organization_faq", {"slug": world.org.slug}, lambda: Organization.objects.get(pk=world.org.pk).faq),
    ]


def test_faq_tools_replace_the_list_and_sanitize(world: World) -> None:
    for name, ids, stored in _cases(world):
        result = ok(world.mcp, name, {**ids, "entries": ENTRIES})
        assert [e["question"] for e in result["faq"]] == ["Is there parking?", "Dress code?"], name
        assert "<script>" not in stored()[0]["answer"], name

        ok(world.mcp, name, {**ids, "entries": []})
        assert stored() == [], name


def test_faq_tools_refuse_a_stale_version(world: World) -> None:
    for name, ids, stored in _cases(world):
        first = ok(world.mcp, name, {**ids, "entries": ENTRIES})
        version = first["version"]
        assert version, name

        ok(world.mcp, name, {**ids, "entries": ENTRIES[:1], "version": version})

        stale = world.mcp.call(name, {**ids, "entries": [], "version": version})
        assert stale["isError"] is True and stale["structuredContent"]["status"] == 412, name
        assert len(stored()) == 1, name


def test_faq_tools_refuse_a_call_without_entries(world: World) -> None:
    for name, ids, stored in _cases(world):
        ok(world.mcp, name, {**ids, "entries": ENTRIES})
        result = world.mcp.call(name, ids)
        assert result["isError"] is True, name
        assert len(stored()) == 2, name
