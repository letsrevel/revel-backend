"""MCP ``create_organization_resource`` (#1762, part 4): form-encoded dispatch to a ``Form[...]`` REST route."""

import typing as t

import pytest

from accounts.models import RevelUser
from events.models import AdditionalResource
from mcp_server import tools
from mcp_server.tests.catalog_world import World, ok
from mcp_server.tests.conftest import McpClient, make_token
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db

TOOL = "create_organization_resource"


def test_create_link_resource_attaches_to_an_event_and_a_series(world: World) -> None:
    out = ok(
        world.mcp,
        TOOL,
        {
            "slug": world.org.slug,
            "name": "Venue map",
            "resource_type": "link",
            "link": "https://example.com/map",
            "event_ids": [world.event, world.open_event],
            "event_series_ids": [world.series],
        },
    )
    resource = AdditionalResource.objects.get(pk=out["id"])
    assert resource.organization == world.org
    assert resource.resource_type == AdditionalResource.ResourceTypes.LINK
    assert resource.link == "https://example.com/map"
    assert resource.visibility == "members-only"
    assert {str(e) for e in resource.events.values_list("pk", flat=True)} == {world.event, world.open_event}
    assert {str(s) for s in resource.event_series.values_list("pk", flat=True)} == {world.series}


def test_create_text_resource_and_hide_it_from_the_organization_page(world: World) -> None:
    out = ok(
        world.mcp,
        TOOL,
        {
            "slug": world.org.slug,
            "name": "House rules",
            "resource_type": "text",
            "text": "Be kind.",
            "visibility": "staff-only",
            "display_on_organization_page": False,
        },
    )
    resource = AdditionalResource.objects.get(pk=out["id"])
    assert resource.text == "Be kind."
    assert resource.display_on_organization_page is False
    assert resource.visibility == "staff-only"


def test_input_schema_offers_only_link_and_text(world: World) -> None:
    tool = next(tool for tool in tools.TOOLS if tool.name == TOOL)
    assert tool.listing()["inputSchema"]["properties"]["resource_type"]["enum"] == ["link", "text"]


def test_file_resource_is_refused_by_the_route(world: World) -> None:
    """The schema hides FILE; a caller who sends it anyway gets the route's 400 (no file can travel over MCP)."""
    before = AdditionalResource.objects.count()
    result = world.mcp.call(TOOL, {"slug": world.org.slug, "name": "x", "resource_type": "file"})
    assert result["isError"] is True
    assert AdditionalResource.objects.count() == before


def test_mismatched_content_is_refused_by_route_validation(world: World) -> None:
    before = AdditionalResource.objects.count()
    result = world.mcp.call(TOOL, {"slug": world.org.slug, "resource_type": "link", "text": "no link here"})
    assert result["isError"] is True
    assert AdditionalResource.objects.count() == before


def test_an_event_outside_the_organization_is_refused(world: World) -> None:
    before = AdditionalResource.objects.count()
    result = world.mcp.call(
        TOOL,
        {
            "slug": world.org.slug,
            "resource_type": "link",
            "link": "https://example.com",
            "event_ids": ["00000000-0000-0000-0000-000000000001"],
        },
    )
    assert result["isError"] is True
    assert AdditionalResource.objects.count() == before


def test_a_user_who_cannot_edit_the_organization_is_refused(
    world: World, django_user_model: type[RevelUser], oauth_app: OAuthApplication
) -> None:
    stranger = django_user_model.objects.create_user(
        username="stranger", email="stranger@example.com", password="pass", email_verified=True
    )
    outsider = McpClient(make_token(stranger, oauth_app))
    before = AdditionalResource.objects.count()
    result = outsider.call(
        TOOL, {"slug": world.org.slug, "name": "x", "resource_type": "link", "link": "https://example.com"}
    )
    assert result["isError"] is True
    assert AdditionalResource.objects.count() == before


@pytest.mark.parametrize("visibility", ["public", "unlisted", "private", "attendees-only"])
def test_a_resource_visible_beyond_members_needs_confirm(world: World, visibility: str) -> None:
    args: dict[str, t.Any] = {
        "slug": world.org.slug,
        "name": "Open guide",
        "resource_type": "link",
        "link": "https://example.com/open",
        "visibility": visibility,
    }
    before = AdditionalResource.objects.count()
    preview = ok(world.mcp, TOOL, args)
    assert preview["preview"] is True
    assert AdditionalResource.objects.count() == before
    done = ok(world.mcp, TOOL, {**args, "confirm": True})
    assert "preview" not in done
    assert AdditionalResource.objects.get(pk=done["id"]).visibility == visibility


@pytest.mark.parametrize("visibility", [None, "members-only", "staff-only"])
def test_a_resource_inside_the_organization_needs_no_confirm(world: World, visibility: str | None) -> None:
    args: dict[str, t.Any] = {
        "slug": world.org.slug,
        "name": "Internal",
        "resource_type": "text",
        "text": "Internal notes",
    }
    if visibility is not None:
        args["visibility"] = visibility
    out = ok(world.mcp, TOOL, args)
    assert "preview" not in out
    assert AdditionalResource.objects.filter(pk=out["id"]).exists()
