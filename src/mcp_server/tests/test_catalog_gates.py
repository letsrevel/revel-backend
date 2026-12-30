"""MCP catalog gates, later review rounds: confirm gaps, organization profile, URL quoting."""

import dataclasses
import json
import typing as t
import uuid

import pytest

from events.models import (
    Announcement,
    Event,
    EventSeatOverride,
    EventSeries,
    Organization,
    OrganizationQuestionnaire,
    PotluckItem,
    VenueSeat,
)
from mcp_server import tools
from mcp_server.tests.catalog_world import World, ok, preview_then_confirm, snapshot
from questionnaires.models import MultipleChoiceOption, Questionnaire

pytestmark = pytest.mark.django_db

# --- (g) later review rounds: confirm gaps, organization profile, URL quoting ------------------------------------


def test_org_visibility_public_needs_confirm_but_a_description_does_not(world: World) -> None:
    slug = world.org.slug
    plain = ok(world.mcp, "update_organization", {"slug": slug, "description": "Just words"})
    assert "preview" not in plain
    assert Organization.objects.get(pk=world.org.pk).description == "Just words"
    Organization.objects.filter(pk=world.org.pk).update(visibility=Organization.Visibility.MEMBERS_ONLY)
    preview_then_confirm(world, "update_organization", {"slug": slug, "visibility": "public"})
    assert Organization.objects.get(pk=world.org.pk).visibility == Organization.Visibility.PUBLIC
    # A live public event would block the lowering (#1882): unpublish them first.
    Event.objects.filter(organization=world.org).update(status=Event.EventStatus.DRAFT)
    quiet = ok(world.mcp, "update_organization", {"slug": slug, "visibility": "members-only"})
    assert "preview" not in quiet


def test_org_contact_method_email_needs_confirm(world: World) -> None:
    """``contact_method=email`` publishes the contact mailbox in public payloads (review R2-4)."""
    Organization.objects.filter(pk=world.org.pk).update(
        contact_email="org-contact@example.org",
        contact_email_verified=True,
        contact_method=Organization.ContactMethod.NONE,
    )
    preview_then_confirm(world, "update_organization", {"slug": world.org.slug, "contact_method": "email"})
    assert Organization.objects.get(pk=world.org.pk).contact_method == Organization.ContactMethod.EMAIL


def test_org_confirm_notices_are_separate(world: World) -> None:
    from mcp_server.catalog.organization import CONTACT_NOTICE, VISIBLE_NOTICE

    slug = world.org.slug
    Organization.objects.filter(pk=world.org.pk).update(visibility=Organization.Visibility.MEMBERS_ONLY)
    contact = ok(world.mcp, "update_organization", {"slug": slug, "contact_method": "email"})
    assert contact["will_happen"] == CONTACT_NOTICE
    assert VISIBLE_NOTICE not in contact["will_happen"]
    visible = ok(world.mcp, "update_organization", {"slug": slug, "visibility": "public"})
    assert visible["will_happen"] == VISIBLE_NOTICE
    both = ok(world.mcp, "update_organization", {"slug": slug, "visibility": "public", "contact_method": "email"})
    assert VISIBLE_NOTICE in both["will_happen"] and CONTACT_NOTICE in both["will_happen"]


def test_org_tool_has_no_money_or_membership_policy_input(world: World) -> None:
    result = world.mcp.call("update_organization", {"slug": world.org.slug, "revenue_report_cadence": "weekly"})
    assert result["isError"] is True and result["structuredContent"]["status"] == 422


def test_update_announcement_audience_change_needs_confirm_even_when_scheduled(world: World) -> None:
    Announcement.objects.filter(pk=world.announcement).update(target_all_members=False, target_staff_only=True)
    ok(
        world.mcp,
        "schedule_announcement",
        {
            "slug": world.org.slug,
            "announcement_id": world.announcement,
            "scheduled_at": "2031-01-01T10:00:00Z",
            "confirm": True,
        },
    )
    assert Announcement.objects.get(pk=world.announcement).status == Announcement.AnnouncementStatus.SCHEDULED
    args = {"slug": world.org.slug, "announcement_id": world.announcement, "target_all_members": True}
    before = snapshot()
    preview = ok(world.mcp, "update_announcement", args)
    assert preview["preview"] is True and "details" in preview
    assert snapshot() == before
    ok(world.mcp, "update_announcement", {**args, "target_staff_only": False, "confirm": True})
    assert Announcement.objects.get(pk=world.announcement).target_all_members is True


_ANNOUNCEMENT_CHANGES: dict[str, t.Callable[[World], dict[str, t.Any]]] = {
    "title": lambda w: {"title": "T"},
    "resend_to_new_signups": lambda w: {"resend_to_new_signups": True},
    "past_visibility": lambda w: {"past_visibility": True},
}


@pytest.mark.parametrize("change", sorted(_ANNOUNCEMENT_CHANGES))
def test_update_announcement_title_and_resend_need_confirm(world: World, change: str) -> None:
    """The subject and later-signup resends change what a scheduled send says or who gets it (review R2-3)."""
    # A resend needs an event-targeted announcement (route rule). Target the event in the DB so that the
    # flag alone, not ``event_id``, is what the gate must catch.
    Announcement.objects.filter(pk=world.announcement).update(
        event_id=world.event, target_all_members=False, past_visibility=False
    )
    args = {"slug": world.org.slug, "announcement_id": world.announcement, **_ANNOUNCEMENT_CHANGES[change](world)}
    preview_then_confirm(world, "update_announcement", args)
    if change == "past_visibility":
        assert Announcement.objects.get(pk=world.announcement).past_visibility is True


def test_update_announcement_without_content_or_audience_change_needs_no_confirm(world: World) -> None:
    out = ok(world.mcp, "update_announcement", {"slug": world.org.slug, "announcement_id": world.announcement})
    assert "preview" not in out


def test_series_template_gate_depends_on_propagation_and_fields(world: World) -> None:
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    assert "preview" not in ok(world.mcp, "update_series_template", {**base, "name": "No propagation"})
    assert "preview" not in ok(
        world.mcp, "update_series_template", {**base, "propagate": "all_future", "description": "Words"}
    )
    assert "preview" not in ok(world.mcp, "update_series_template", {**base, "propagate": "none", "name": "Still none"})
    # Visibility reaches every future generation even without propagation (review R2-6).
    preview_then_confirm(world, "update_series_template", {**base, "visibility": "private"})
    preview_then_confirm(
        world, "update_series_template", {**base, "propagate": "future_unmodified", "visibility": "private"}
    )


def test_series_window_change_on_an_auto_publishing_series_needs_confirm(world: World) -> None:
    """With auto_publish already on, a wider window makes the next run create OPEN occurrences and notify."""
    EventSeries.objects.filter(pk=world.rec_series).update(auto_publish=True)
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    before = snapshot()
    preview = ok(world.mcp, "update_series_recurrence", {**base, "generation_window_weeks": 12})
    assert preview["preview"] is True and "auto-publishes" in preview["will_happen"]
    assert snapshot() == before
    assert EventSeries.objects.get(pk=world.rec_series).generation_window_weeks == 8
    done = ok(world.mcp, "update_series_recurrence", {**base, "generation_window_weeks": 12, "confirm": True})
    assert "preview" not in done
    assert EventSeries.objects.get(pk=world.rec_series).generation_window_weeks == 12


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_auto_publish_gate_fails_closed_on_lenient_truthy_values(world: World, value: t.Any) -> None:
    """The route parses "true"/1 as True, so the gate must not let them skip the preview (review R2-2)."""
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    before = snapshot()
    preview = ok(world.mcp, "update_series_recurrence", {**base, "auto_publish": value})
    assert preview["preview"] is True
    assert snapshot() == before
    assert "preview" not in ok(world.mcp, "update_series_recurrence", {**base, "auto_publish": False})


def test_resource_visibility_needs_confirm_but_a_name_does_not(world: World) -> None:
    base = {"slug": world.org.slug, "resource_id": world.resource}
    assert "preview" not in ok(world.mcp, "update_organization_resource", {**base, "name": "Guide 2"})
    preview_then_confirm(world, "update_organization_resource", {**base, "display_on_organization_page": False})


@pytest.mark.parametrize(
    "field", ["visibility_settings", "is_open_ended", "waitlist_open", "max_attendees", "event_type", "venue_id"]
)
def test_update_event_gates_every_attendee_visible_field(field: str, world: World) -> None:
    values: dict[str, t.Any] = {
        "visibility_settings": {"show_attendee_count": "private"},
        "max_attendees": 500,
        "event_type": "members-only",
        "venue_id": world.venue,
    }
    value: t.Any = values.get(field, True)
    out = ok(world.mcp, "update_event", {"event_id": world.event, field: value})
    assert out["preview"] is True, f"{field}: no preview"
    assert "waitlist" in out["will_happen"]


@pytest.mark.parametrize(
    ("field", "value", "notifies"),
    [
        ("name", "Renamed", True),
        ("address", "Main Street 1", True),
        ("is_open_ended", True, True),
        ("visibility_settings", {"show_capacity": True}, False),
        ("max_attendees", 500, False),
        ("waitlist_open", True, False),
    ],
)
def test_update_event_mentions_notifications_only_when_some_go_out(
    field: str, value: t.Any, notifies: bool, world: World
) -> None:
    """Only the fields that send "Event Updated" may announce it (#2016)."""
    out = ok(world.mcp, "update_event", {"event_id": world.event, field: value})
    assert ("notified" in out["will_happen"]) is notifies


_SEAT_LABELS = ("Box 1", "Reihe \u00c4", "\u0420\u044f\u0434 1", "\u20ac1")


@pytest.mark.parametrize("label", _SEAT_LABELS)
def test_seat_labels_with_spaces_and_unicode_reach_the_route_unquoted(label: str, world: World) -> None:
    """Spaces, latin-1 and non-latin-1 labels reach the by-label route as WSGI would pass them (PEP 3333)."""
    for name in _SEAT_LABELS:
        VenueSeat.objects.create(sector_id=world.sector, label=name)
    out = ok(
        world.mcp,
        "update_venue_seat",
        {
            "slug": world.org.slug,
            "venue_id": world.venue,
            "sector_id": world.sector,
            "label": label,
            "is_accessible": True,
        },
    )
    assert out["label"] == label
    assert {s.label: s.is_accessible for s in VenueSeat.objects.filter(sector_id=uuid.UUID(world.sector))} == {
        name: name == label for name in _SEAT_LABELS
    }


def test_update_venue_seat_is_active_needs_confirm(world: World) -> None:
    seat = VenueSeat.objects.create(sector_id=world.sector, label="A1", is_active=False)
    args = {"slug": world.org.slug, "venue_id": world.venue, "sector_id": world.sector, "label": "A1"}
    preview = ok(world.mcp, "update_venue_seat", {**args, "is_active": True})
    assert preview["preview"] is True and "on sale" in preview["will_happen"]
    seat.refresh_from_db()
    assert seat.is_active is False
    assert "preview" not in ok(world.mcp, "update_venue_seat", {**args, "is_active": True, "confirm": True})
    seat.refresh_from_db()
    assert seat.is_active is True


@pytest.mark.parametrize("flag", [True, "true", 1, "no", None])
def test_seat_gates_fail_closed_on_anything_but_explicit_false(flag: t.Any) -> None:
    for name in ("update_venue_seats", "create_venue_seats"):
        gate = tools.BY_NAME[name].confirm
        assert gate is not None
        assert gate({"seats": [{"label": "A1", "is_active": flag}]}) is not None
    one = tools.BY_NAME["update_venue_seat"].confirm
    assert one is not None
    assert (one({"is_active": flag}) is not None) == (flag is not None)


def test_seat_gates_let_inactive_and_unrelated_edits_through() -> None:
    bulk_update = tools.BY_NAME["update_venue_seats"].confirm
    bulk_create = tools.BY_NAME["create_venue_seats"].confirm
    one = tools.BY_NAME["update_venue_seat"].confirm
    assert bulk_update is not None and bulk_create is not None and one is not None
    assert bulk_update({"seats": [{"label": "A1", "row": "B"}]}) is None
    assert bulk_update({"seats": [{"label": "A1", "is_active": False}]}) is None
    assert bulk_create({"seats": [{"label": "A1", "is_active": False}]}) is None
    assert one({"label": "A1", "row": "B"}) is None and one({"is_active": False}) is None
    # A new seat is active by default, so omitting the flag still needs the confirmation.
    assert bulk_create({"seats": [{"label": "A1"}]}) is not None
    assert bulk_update({"seats": "garbage"}) is None and bulk_create({}) is not None


def test_update_questionnaire_confirm_set_includes_screening_fields() -> None:
    gate = next(tl for tl in tools.TOOLS if tl.name == "update_questionnaire").confirm
    assert gate is not None
    for field in (
        "requires_evaluation",
        "evaluation_mode",
        "min_score",
        "llm_guidelines",
        "members_exempt",
        "questionnaire_type",
        "per_event",
    ):
        notice = gate({field: 1})
        assert notice is not None and "how applicants are screened" in notice, field
    for field in ("max_attempts", "can_retake_after", "max_submission_age"):
        assert gate({field: 1}) is None, f"{field} tunes screening and is not gated"
    assert gate({"name": "Renamed"}) is None


@pytest.mark.parametrize(
    "field", ["requires_evaluation", "min_score", "members_exempt", "questionnaire_type", "per_event"]
)
def test_update_questionnaire_screening_change_needs_confirm(field: str, world: World) -> None:
    value: t.Any = {
        "requires_evaluation": False,
        "min_score": 50,
        "members_exempt": True,
        "questionnaire_type": "generic",
        "per_event": True,
    }[field]
    q = Questionnaire.objects.get(pk=Questionnaire.objects.get(org_questionnaires__pk=world.questionnaire).pk)
    args = {"org_questionnaire_id": world.questionnaire, "name": "Q", field: value}
    before = Questionnaire.objects.filter(pk=q.pk).values().get()
    preview = ok(world.mcp, "update_questionnaire", args)
    assert preview["preview"] is True and "how applicants are screened" in preview["will_happen"]
    assert Questionnaire.objects.filter(pk=q.pk).values().get() == before
    done = ok(world.mcp, "update_questionnaire", {**args, "confirm": True})
    assert "preview" not in done
    plain = ok(world.mcp, "update_questionnaire", {"org_questionnaire_id": world.questionnaire, "name": "Q2"})
    assert "preview" not in plain


@pytest.mark.parametrize("bad", [["public"], {"a": 1}])
def test_org_visibility_that_is_not_a_string_previews_then_the_route_refuses(bad: t.Any, world: World) -> None:
    args = {"slug": world.org.slug, "visibility": bad}
    preview = ok(world.mcp, "update_organization", args)
    assert preview["preview"] is True
    result = world.mcp.call("update_organization", {**args, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 422


def test_a_confirm_callable_that_raises_fails_closed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(args: dict[str, t.Any]) -> str | None:
        raise TypeError("unhashable")

    tool = next(tl for tl in tools.TOOLS if tl.name == "update_organization")
    monkeypatch.setitem(tools.BY_NAME, "update_organization", dataclasses.replace(tool, confirm=boom))
    out = ok(world.mcp, "update_organization", {"slug": world.org.slug, "description": "x"})
    assert out["preview"] is True


def test_organization_tool_has_no_membership_policy_input() -> None:
    props = next(tl for tl in tools.TOOLS if tl.name == "update_organization").listing()["inputSchema"]["properties"]
    assert "accept_membership_requests" not in props


def test_preview_echoes_arguments_within_the_budget(world: World) -> None:
    args = {"slug": world.org.slug, "announcement_id": world.announcement, "body": "x" * 90_000}
    out = ok(world.mcp, "update_announcement", args)
    assert out["preview"] is True
    assert len(json.dumps(out["arguments"])) < 20_000
    assert out["arguments"]["output_truncated"] is True


# --- CodeRabbit round 2 ---------------------------------------------------------------------------------------


def test_series_template_event_type_is_always_gated(world: World) -> None:
    """Every future generation copies the template, so the event type needs confirm with or without propagate."""
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    preview_then_confirm(world, "update_series_template", {**base, "event_type": "public"})
    preview_then_confirm(world, "update_series_template", {**base, "propagate": "all_future", "event_type": "public"})
    assert "preview" not in ok(world.mcp, "update_series_template", {**base, "name": "Name only"})


def _seat_event(world: World) -> tuple[str, VenueSeat]:
    Event.objects.filter(pk=world.event).update(venue_id=world.venue)
    return world.event, VenueSeat.objects.create(sector_id=world.sector, label="B1")


def test_block_seats_without_release_needs_no_confirm(world: World) -> None:
    event, seat = _seat_event(world)
    body = {"event_id": event, "set": [{"seat_id": str(seat.id), "status": "held"}]}
    assert "preview" not in ok(world.mcp, "block_seats", body)
    assert EventSeatOverride.objects.filter(seat=seat).count() == 1
    assert "preview" not in ok(world.mcp, "block_seats", {"event_id": event, "release_seat_ids": []})
    assert EventSeatOverride.objects.filter(seat=seat).count() == 1


def test_block_seats_release_needs_confirm(world: World) -> None:
    event, seat = _seat_event(world)
    EventSeatOverride.objects.create(event_id=event, seat=seat, status=EventSeatOverride.OverrideStatus.HELD)
    args = {"event_id": event, "release_seat_ids": [str(seat.id)]}
    preview = ok(world.mcp, "block_seats", args)
    assert preview["preview"] is True and "Releases blocked seats" in preview["will_happen"]
    assert EventSeatOverride.objects.filter(seat=seat).count() == 1
    assert "preview" not in ok(world.mcp, "block_seats", {**args, "confirm": True})
    assert EventSeatOverride.objects.filter(seat=seat).count() == 0


@pytest.mark.parametrize("bad", ["not-a-list", 1, {"a": 1}])
def test_block_seats_gate_fails_closed_on_a_non_list_release(bad: t.Any) -> None:
    from mcp_server.catalog.tickets import RELEASE_NOTICE

    gate = tools.BY_NAME["block_seats"].confirm
    assert gate is not None
    assert gate({"release_seat_ids": bad}) == RELEASE_NOTICE
    assert gate({}) is None and gate({"release_seat_ids": []}) is None


@pytest.fixture
def mc_option(world: World) -> dict[str, t.Any]:
    question = ok(
        world.mcp,
        "create_multiple_choice_question",
        {
            "org_questionnaire_id": world.questionnaire,
            "question": "Pick",
            "options": [{"option": "yes", "is_correct": True, "order": 3}],
        },
    )
    return {"org_questionnaire_id": world.questionnaire, "option_id": question["options"][0]["id"]}


def test_option_update_must_send_every_field(world: World, mc_option: dict[str, t.Any]) -> None:
    before = list(MultipleChoiceOption.objects.values())
    result = world.mcp.call("update_multiple_choice_option", {**mc_option, "option": "x"})
    assert result["isError"] is True
    detail = result["structuredContent"]["detail"]
    assert result["structuredContent"]["status"] == 422
    assert "is_correct" in detail and "order" in detail and "replaces every field" in detail
    assert list(MultipleChoiceOption.objects.values()) == before
    done = ok(world.mcp, "update_multiple_choice_option", {**mc_option, "option": "x", "is_correct": True, "order": 3})
    assert done["is_correct"] is True and done["order"] == 3 and done["option"] == "x"
    assert MultipleChoiceOption.objects.get(pk=mc_option["option_id"]).is_correct is True


def test_a_missing_field_is_refused_before_the_confirm_check(world: World) -> None:
    """The require_body check runs first, so a partial call never reaches a preview or the route."""
    section = {"org_questionnaire_id": world.questionnaire, "section_id": str(uuid.uuid4())}
    result = world.mcp.call("update_questionnaire_section", section)
    assert result["isError"] is True and result["structuredContent"]["status"] == 422
    assert "Missing argument(s): name" in result["structuredContent"]["detail"]


# --- (h) potluck, unschedule, questionnaire assignment (#1762, PR-B) ----------------------------------------------


def test_update_potluck_item_cannot_claim(world: World) -> None:
    """The organizer tool never claims: ``claim`` is hidden, so sending it is refused and the item keeps its owner."""
    item = PotluckItem.objects.get(pk=world.potluck_item)
    PotluckItem.objects.filter(pk=item.pk).update(assignee=None)
    args = {"event_id": world.open_event, "item_id": world.potluck_item, "name": "Pasta", "item_type": "food"}
    assert "claim" not in tools.BY_NAME["update_potluck_item"].listing()["inputSchema"]["properties"]
    result = world.mcp.call("update_potluck_item", {**args, "claim": True})
    assert result["isError"] is True
    assert PotluckItem.objects.get(pk=item.pk).name == "Salad"
    ok(world.mcp, "update_potluck_item", args)
    updated = PotluckItem.objects.get(pk=item.pk)
    assert updated.name == "Pasta" and updated.assignee_id is None


def test_update_potluck_item_returns_flags_without_confirm(world: World) -> None:
    """The PUT response carries real flags (#1808) and an edit is silent, so no confirm is needed (#1806)."""
    assert PotluckItem.objects.get(pk=world.potluck_item).assignee_id is not None
    args = {"event_id": world.open_event, "item_id": world.potluck_item, "name": "Pasta", "item_type": "food"}
    out = ok(world.mcp, "update_potluck_item", args)
    assert out["name"] == "Pasta"
    assert out["is_assigned"] is True and out["is_owned"] is True
    assert "note" not in out


def test_list_potluck_items_names_no_person(world: World) -> None:
    out = ok(world.mcp, "list_potluck_items", {"event_id": world.open_event})
    row = out["items"][0]
    assert row["is_assigned"] is True and row["is_owned"] is True and "note" not in row
    assert not {"assignee", "assignee_id", "created_by", "created_by_name"} & set(row)


def test_set_questionnaire_events_unassigns_the_left_out_event(world: World) -> None:
    questionnaire = OrganizationQuestionnaire.objects.get(pk=world.questionnaire)
    questionnaire.events.set(Event.objects.filter(pk__in=[world.event, world.open_event]))
    args = {"org_questionnaire_id": world.questionnaire, "event_ids": [world.event]}
    preview = ok(world.mcp, "set_questionnaire_events", args)
    assert preview["preview"] is True
    assert {e["id"] for e in preview["details"]["events"]} == {world.event, world.open_event}
    assert questionnaire.events.count() == 2
    ok(world.mcp, "set_questionnaire_events", {**args, "confirm": True})
    assert [str(pk) for pk in questionnaire.events.values_list("pk", flat=True)] == [world.event]


def test_set_questionnaire_series_unassigns_the_left_out_series(world: World) -> None:
    questionnaire = OrganizationQuestionnaire.objects.get(pk=world.questionnaire)
    questionnaire.event_series.set(EventSeries.objects.filter(pk__in=[world.series, world.rec_series]))
    args = {"org_questionnaire_id": world.questionnaire, "event_series_ids": [world.series]}
    assert ok(world.mcp, "set_questionnaire_series", args)["preview"] is True
    assert questionnaire.event_series.count() == 2
    ok(world.mcp, "set_questionnaire_series", {**args, "confirm": True})
    assert [str(pk) for pk in questionnaire.event_series.values_list("pk", flat=True)] == [world.series]


def test_unschedule_announcement_turns_a_scheduled_one_into_a_draft(world: World) -> None:
    args = {"slug": world.org.slug, "announcement_id": world.announcement}
    ok(world.mcp, "schedule_announcement", {**args, "scheduled_at": "2031-01-01T10:00:00Z", "confirm": True})
    assert Announcement.objects.get(pk=world.announcement).status == Announcement.AnnouncementStatus.SCHEDULED
    out = ok(world.mcp, "unschedule_announcement", args)
    assert "preview" not in out
    announcement = Announcement.objects.get(pk=world.announcement)
    assert announcement.status == Announcement.AnnouncementStatus.DRAFT and announcement.scheduled_at is None
    again = world.mcp.call("unschedule_announcement", args)
    assert again["isError"] is True


@pytest.mark.parametrize("change", [{"waitlist_open": False}, {"max_attendees": 500}])
def test_series_template_gates_waitlist_and_capacity_when_propagated(world: World, change: dict[str, t.Any]) -> None:
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    assert "preview" not in ok(world.mcp, "update_series_template", {**base, **change})
    assert "preview" not in ok(world.mcp, "update_series_template", {**base, **change, "propagate": "none"})
    preview_then_confirm(world, "update_series_template", {**base, **change, "propagate": "all_future"})


def test_update_event_series_pass_links_need_confirm(world: World) -> None:
    """The links give pass holders tickets and notices, so they preview first."""
    link = {"series_pass_id": str(uuid.uuid4()), "tier_id": str(uuid.uuid4())}
    out = ok(world.mcp, "update_event", {"event_id": world.event, "series_pass_links": [link]})
    assert out["preview"] is True
    assert "pass holders" in out["will_happen"]


@pytest.mark.parametrize("links", [[], None])
def test_update_event_without_new_series_pass_links_needs_no_confirm(world: World, links: list[t.Any] | None) -> None:
    out = ok(world.mcp, "update_event", {"event_id": world.event, "series_pass_links": links})
    assert "preview" not in out


def test_series_template_preview_names_the_waitlist_effect_next_to_a_visibility_change(world: World) -> None:
    args = {"slug": world.org.slug, "series_id": world.rec_series, "propagate": "all_future"}
    out = ok(world.mcp, "update_series_template", {**args, "event_type": "public", "waitlist_open": False})
    assert "who can attend" in out["will_happen"]
    assert "ends pending waitlist offers" in out["will_happen"]
