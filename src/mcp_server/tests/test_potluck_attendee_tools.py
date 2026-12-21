"""MCP attendee potluck tools (#1911): act for the connected user only, confirm, and never show another person."""

import typing as t

import pytest

from accounts.models import RevelUser
from events.models import Event, EventRSVP, PotluckItem
from mcp_server.tests.catalog_world import World, ok
from mcp_server.tests.conftest import ALL_SCOPES, McpClient, make_token
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db

PERSON_KEYS = {"assignee", "assignee_id", "assignee_name", "created_by", "created_by_id", "created_by_name", "note"}


@pytest.fixture
def attendee(django_user_model: type[RevelUser], world: World) -> RevelUser:
    """A verified YES-RSVP attendee of the open event, with an open potluck. Not owner, not staff."""
    user = django_user_model.objects.create_user(username="att_u", email="att_u@example.com", password="pass")
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    Event.objects.filter(pk=world.open_event).update(potluck_open=True)
    EventRSVP.objects.create(event_id=world.open_event, user=user, status=EventRSVP.RsvpStatus.YES)
    return user


@pytest.fixture
def att_mcp(attendee: RevelUser, oauth_app: OAuthApplication) -> McpClient:
    return McpClient(make_token(attendee, oauth_app, ALL_SCOPES))


def _free_item(world: World) -> PotluckItem:
    return PotluckItem.objects.create(
        event_id=world.open_event, name="Bread", item_type="food", created_by=world.org.owner, note="secret note"
    )


def test_add_and_claim_assigns_the_caller_after_confirm(
    world: World, attendee: RevelUser, att_mcp: McpClient, django_capture_on_commit_callbacks: t.Any
) -> None:
    args = {"event_id": world.open_event, "name": "Cheese", "item_type": "food", "note": "mine"}
    preview = ok(att_mcp, "add_and_claim_potluck_item", args)
    assert preview["preview"] is True
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()

    with django_capture_on_commit_callbacks(execute=True):
        out = ok(att_mcp, "add_and_claim_potluck_item", {**args, "confirm": True})

    item = PotluckItem.objects.get(event_id=world.open_event, name="Cheese")
    assert item.assignee_id == attendee.id and item.created_by_id == attendee.id
    assert out["is_owned"] is True and out["is_assigned"] is True
    assert not PERSON_KEYS & set(out)


def test_claim_is_not_an_input_of_add_and_claim(world: World, attendee: RevelUser, att_mcp: McpClient) -> None:
    """``claim`` is fixed to true by the tool, so a caller cannot pass it (and cannot turn it off)."""
    args = {"event_id": world.open_event, "name": "Cheese", "item_type": "food", "confirm": True}
    result = att_mcp.call("add_and_claim_potluck_item", {**args, "claim": False})
    assert result["isError"] is True
    assert not PotluckItem.objects.filter(event_id=world.open_event, name="Cheese").exists()


def test_add_and_claim_always_claims(world: World, attendee: RevelUser, att_mcp: McpClient) -> None:
    """The fixed ``claim=True`` is what makes the created item the caller's."""
    ok(
        att_mcp,
        "add_and_claim_potluck_item",
        {"event_id": world.open_event, "name": "Cheese", "item_type": "food", "confirm": True},
    )
    assert PotluckItem.objects.get(event_id=world.open_event, name="Cheese").assignee_id == attendee.id


def test_claim_a_free_item(world: World, attendee: RevelUser, att_mcp: McpClient) -> None:
    item = _free_item(world)
    args = {"event_id": world.open_event, "item_id": str(item.id)}
    assert ok(att_mcp, "claim_potluck_item", args)["preview"] is True
    assert PotluckItem.objects.get(pk=item.pk).assignee_id is None

    out = ok(att_mcp, "claim_potluck_item", {**args, "confirm": True})

    assert PotluckItem.objects.get(pk=item.pk).assignee_id == attendee.id
    assert out["is_owned"] is True and not PERSON_KEYS & set(out)


def test_claim_of_an_item_someone_else_holds_names_nobody(
    world: World, att_mcp: McpClient, django_user_model: type[RevelUser]
) -> None:
    holder = django_user_model.objects.create_user(
        username="holder_u", email="holder_u@example.com", password="pass", first_name="Hidden", last_name="Holder"
    )
    item = _free_item(world)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=holder)

    result = att_mcp.call(
        "claim_potluck_item", {"event_id": world.open_event, "item_id": str(item.id), "confirm": True}
    )

    assert result["isError"] is True
    text = str(result)
    for secret in (holder.email, holder.username, str(holder.id), "Hidden", "Holder"):
        assert secret not in text
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == holder.id


def test_unclaim_by_the_holder(world: World, attendee: RevelUser, att_mcp: McpClient) -> None:
    item = _free_item(world)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=attendee)
    args = {"event_id": world.open_event, "item_id": str(item.id)}
    assert ok(att_mcp, "unclaim_potluck_item", args)["preview"] is True
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == attendee.id

    out = ok(att_mcp, "unclaim_potluck_item", {**args, "confirm": True})

    assert PotluckItem.objects.get(pk=item.pk).assignee_id is None
    assert out["is_assigned"] is False and not PERSON_KEYS & set(out)


def test_unclaim_by_a_non_holder_is_an_error(
    world: World, att_mcp: McpClient, django_user_model: type[RevelUser]
) -> None:
    holder = django_user_model.objects.create_user(username="holder_u", email="holder_u@example.com", password="pass")
    item = _free_item(world)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=holder)
    result = att_mcp.call(
        "unclaim_potluck_item", {"event_id": world.open_event, "item_id": str(item.id), "confirm": True}
    )
    assert result["isError"] is True
    assert PotluckItem.objects.get(pk=item.pk).assignee_id == holder.id


def test_list_attendee_items_shows_flags_not_people(world: World, attendee: RevelUser, att_mcp: McpClient) -> None:
    item = _free_item(world)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=attendee)
    out = ok(att_mcp, "list_attendee_potluck_items", {"event_id": world.open_event})
    rows = out["items"] if "items" in out else out["results"]
    mine = next(r for r in rows if r["name"] == "Bread")
    assert mine["is_owned"] is True and not PERSON_KEYS & set(mine)
