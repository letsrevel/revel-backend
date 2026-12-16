"""MCP ``create_potluck_item`` (#1762): organizer-only, scoped, never claims, confirms, no note in the result."""

import typing as t

import pytest
from django.test.client import Client

from accounts.models import RevelUser
from events.models import OrganizationStaff, PermissionMap, PermissionsSchema, PotluckItem
from mcp_server import tools
from mcp_server.tests.catalog_world import World, ok
from mcp_server.tests.conftest import ALL_SCOPES, McpClient, make_token
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db


@pytest.fixture
def organization_staff_user(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="staff_u", email="staff_u@example.com", password="pass")


@pytest.fixture
def nonmember_user(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="outsider_u", email="outsider_u@example.com", password="pass")


def _args(world: World, **extra: t.Any) -> dict[str, t.Any]:
    return {"event_id": world.open_event, "name": "Cheese", "item_type": "food", "quantity": "2 kg", **extra}


def _client_for(user: RevelUser, app: OAuthApplication, scopes: str = ALL_SCOPES) -> McpClient:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    return McpClient(make_token(user, app, scopes))


def _staff(world: World, user: RevelUser, *, manage_potluck: bool) -> None:
    OrganizationStaff.objects.create(
        organization=world.org,
        user=user,
        permissions=PermissionsSchema(default=PermissionMap(manage_potluck=manage_potluck)).model_dump(mode="json"),
    )


def test_organizer_creates_an_item_after_confirm(world: World, django_capture_on_commit_callbacks: t.Any) -> None:
    args = _args(world, note="for the fondue")
    before = PotluckItem.objects.filter(event_id=world.open_event).count()
    preview = ok(world.mcp, "create_potluck_item", args)
    assert preview["preview"] is True and preview["will_happen"]
    assert "note" not in preview["arguments"] and preview["arguments"]["name"] == "Cheese"
    assert PotluckItem.objects.filter(event_id=world.open_event).count() == before
    with django_capture_on_commit_callbacks(execute=True):
        out = ok(world.mcp, "create_potluck_item", {**args, "confirm": True})
    item = PotluckItem.objects.get(event_id=world.open_event, name="Cheese")
    assert item.assignee_id is None and item.created_by_id == world.org.owner_id and item.note == "for the fondue"
    # Same result shape as update_potluck_item: flags in, note out, no person.
    assert out["name"] == "Cheese" and out["is_assigned"] is False and out["is_owned"] is False
    assert "note" not in out
    assert not {"assignee", "assignee_id", "created_by", "created_by_name"} & set(out)


def test_claim_is_not_an_input_and_is_refused(world: World) -> None:
    assert "claim" not in tools.BY_NAME["create_potluck_item"].listing()["inputSchema"]["properties"]
    result = world.mcp.call("create_potluck_item", _args(world, claim=True, confirm=True))
    assert result["isError"] is True
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()


def test_token_without_potluck_scope_is_refused(world: World, oauth_app: OAuthApplication) -> None:
    scopes = ALL_SCOPES.replace("org:potluck", "")
    mcp = _client_for(world.org.owner, oauth_app, scopes)
    result = mcp.call("create_potluck_item", _args(world, confirm=True))
    assert result["isError"] is True and result["structuredContent"]["status"] == 403
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()


def test_staff_without_manage_potluck_is_refused_even_with_the_scope(
    world: World, organization_staff_user: RevelUser, oauth_app: OAuthApplication
) -> None:
    _staff(world, organization_staff_user, manage_potluck=False)
    mcp = _client_for(organization_staff_user, oauth_app)
    result = mcp.call("create_potluck_item", _args(world, confirm=True))
    assert result["isError"] is True and result["structuredContent"]["status"] == 403
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()


def test_staff_with_manage_potluck_can_create(
    world: World, organization_staff_user: RevelUser, oauth_app: OAuthApplication
) -> None:
    _staff(world, organization_staff_user, manage_potluck=True)
    mcp = _client_for(organization_staff_user, oauth_app)
    ok(mcp, "create_potluck_item", _args(world, confirm=True))
    item = PotluckItem.objects.get(event_id=world.open_event, name="Cheese")
    assert item.created_by_id == organization_staff_user.id


def test_a_non_member_is_refused(world: World, nonmember_user: RevelUser, oauth_app: OAuthApplication) -> None:
    mcp = _client_for(nonmember_user, oauth_app)
    result = mcp.call("create_potluck_item", _args(world, confirm=True))
    assert result["isError"] is True and result["structuredContent"]["status"] == 403
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()


def test_the_attendee_route_still_refuses_an_app_token(world: World, token: str) -> None:
    """The session-only create stays session-only: an app token never reaches it, whatever its scopes."""
    response = Client().post(
        f"/api/events/{world.open_event}/potluck/",
        data={"name": "Wine", "item_type": "drink"},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 401
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Wine").exists()


def test_the_organizer_route_refuses_a_session_jwt_without_the_permission(
    world: World, nonmember_user: RevelUser
) -> None:
    """A session JWT passes ScopedJWTAuth with no scope check, so the org permission is the only gate."""
    from ninja_jwt.tokens import RefreshToken

    jwt = str(RefreshToken.for_user(nonmember_user).access_token)  # type: ignore[attr-defined]
    response = Client().post(
        f"/api/events/{world.open_event}/potluck/organizer-items",
        data={"name": "Wine", "item_type": "drink"},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {jwt}",
    )
    assert response.status_code in {403, 404}
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Wine").exists()
