"""Delete tools (#1762, PR-C): preview first, the row goes only after confirm, route refusals reach the model."""

import typing as t

import pytest

from common.models.tags import TagAssignment
from events.models import (
    Announcement,
    Event,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    PotluckItem,
    PriceCategory,
    SeriesPass,
    SeriesPassTierLink,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
)
from events.models.discount_code import DiscountCode
from events.models.misc import AdditionalResource
from mcp_server import tools
from mcp_server.tests.catalog_delete_cases import DELETE_CASES
from mcp_server.tests.catalog_world import World, ok, snapshot
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    QuestionnaireSection,
)

pytestmark = pytest.mark.django_db

#: tool -> (model, key of the argument that names the row, or a callable giving the queryset to count).
GONE: dict[str, t.Callable[[World, dict[str, t.Any]], t.Any]] = {
    "delete_ticket_tier": lambda w, a: TicketTier.objects.filter(pk=a["tier_id"]),
    "delete_series_pass": lambda w, a: SeriesPass.objects.filter(pk=a["pass_id"]),
    "remove_series_pass_tier_link": lambda w, a: SeriesPassTierLink.objects.filter(series_pass_id=a["pass_id"]),
    "delete_event": lambda w, a: Event.objects.filter(pk=a["event_id"]),
    "delete_event_series": lambda w, a: EventSeries.objects.filter(pk=a["series_id"]),
    "delete_announcement": lambda w, a: Announcement.objects.filter(pk=a["announcement_id"]),
    "delete_venue": lambda w, a: Venue.objects.filter(pk=a["venue_id"]),
    "delete_venue_sector": lambda w, a: VenueSector.objects.filter(pk=a["sector_id"]),
    "delete_venue_price_category": lambda w, a: PriceCategory.objects.filter(pk=a["category_id"]),
    "delete_venue_seats": lambda w, a: VenueSeat.objects.filter(sector_id=a["sector_id"], label__in=a["labels"]),
    "delete_discount_code": lambda w, a: DiscountCode.objects.filter(pk=a["code_id"]),
    "delete_membership_plan": lambda w, a: MembershipSubscriptionPlan.objects.filter(pk=a["plan_id"]),
    "delete_membership_tier": lambda w, a: MembershipTier.objects.filter(pk=a["tier_id"]),
    "delete_organization_resource": lambda w, a: AdditionalResource.objects.filter(pk=a["resource_id"]),
    "delete_questionnaire": lambda w, a: OrganizationQuestionnaire.objects.filter(pk=a["org_questionnaire_id"]),
    "delete_questionnaire_section": lambda w, a: QuestionnaireSection.objects.filter(pk=a["section_id"]),
    "delete_questionnaire_mc_question": lambda w, a: MultipleChoiceQuestion.objects.filter(pk=a["question_id"]),
    "delete_questionnaire_ft_question": lambda w, a: FreeTextQuestion.objects.filter(pk=a["question_id"]),
    "delete_questionnaire_mc_option": lambda w, a: MultipleChoiceOption.objects.filter(pk=a["option_id"]),
    "delete_potluck_item": lambda w, a: PotluckItem.objects.filter(pk=a["item_id"]),
    "clear_event_tags": lambda w, a: TagAssignment.objects.filter(object_id=a["event_id"]),
    "clear_organization_tags": lambda w, a: TagAssignment.objects.filter(object_id=str(w.org.pk)),
    "clear_event_series_tags": lambda w, a: TagAssignment.objects.filter(object_id=a["series_id"]),
    "delete_questionnaire_fu_question": lambda w, a: FileUploadQuestion.objects.filter(pk=a["question_id"]),
    "unassign_questionnaire_from_event": lambda w, a: OrganizationQuestionnaire.objects.filter(
        pk=a["org_questionnaire_id"], events=a["event_id"]
    ),
    "unassign_questionnaire_from_series": lambda w, a: OrganizationQuestionnaire.objects.filter(
        pk=a["org_questionnaire_id"], event_series=a["series_id"]
    ),
    # The image cases store "<field>/test.png"; the row matches until the image is removed.
    "remove_event_logo": lambda w, a: Event.objects.filter(pk=a["event_id"], logo="logo/test.png"),
    "remove_event_cover_art": lambda w, a: Event.objects.filter(pk=a["event_id"], cover_art="cover_art/test.png"),
    "remove_series_logo": lambda w, a: EventSeries.objects.filter(pk=a["series_id"], logo="logo/test.png"),
    "remove_series_cover_art": lambda w, a: EventSeries.objects.filter(
        pk=a["series_id"], cover_art="cover_art/test.png"
    ),
    "remove_organization_logo": lambda w, a: Organization.objects.filter(pk=w.org.pk, logo="logo/test.png"),
    "remove_organization_cover_art": lambda w, a: Organization.objects.filter(
        pk=w.org.pk, cover_art="cover_art/test.png"
    ),
}


@pytest.mark.parametrize("name", sorted(GONE))
def test_nothing_is_deleted_until_the_user_confirms(name: str, world: World) -> None:
    args = DELETE_CASES[name](world)
    rows = GONE[name](world, args)
    assert rows.exists(), f"{name}: the case built nothing to delete"
    before = snapshot()
    preview = ok(world.mcp, name, args)
    assert preview["preview"] is True and preview["will_happen"], name
    assert rows.exists() and snapshot() == before, f"{name}: the preview deleted something"
    done = ok(world.mcp, name, {**args, "confirm": True})
    assert done["did"], name
    assert not rows.exists(), f"{name}: the confirmed call left the row"


def test_deleting_a_tier_with_a_sold_ticket_is_refused_with_the_route_error(world: World) -> None:
    args = {"event_id": world.open_event, "tier_id": world.open_tier}
    assert ok(world.mcp, "delete_ticket_tier", args)["preview"] is True
    result = world.mcp.call("delete_ticket_tier", {**args, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 409
    assert TicketTier.objects.filter(pk=world.open_tier).exists()


def test_deleting_an_event_with_an_active_ticket_is_refused_with_the_route_message(world: World) -> None:
    args = {"event_id": world.open_event}
    preview = ok(world.mcp, "delete_event", args)
    assert preview["preview"] is True and preview["details"]["name"] == "Open event"
    # What goes: the attendee count and the tiers, counts only.
    assert "attendee_count" in preview["details"]
    tiers = preview["details"].get("items", preview["details"].get("results"))
    assert tiers and str(world.open_tier) in {str(row["id"]) for row in tiers}
    result = world.mcp.call("delete_event", {**args, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 409
    assert "Cancel the event instead" in result["content"][0]["text"]
    assert Event.objects.filter(pk=world.open_event).exists()


def test_deleting_a_series_whose_event_has_a_ticket_is_refused_with_the_route_message(world: World) -> None:
    Event.objects.filter(pk=world.open_event).update(event_series_id=world.series)
    result = world.mcp.call("delete_event_series", {"series_id": world.series, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 409
    assert "Cancel those events instead" in result["content"][0]["text"]
    assert EventSeries.objects.filter(pk=world.series).exists()
    assert Event.objects.filter(pk=world.open_event).exists()


def test_a_price_category_that_a_tier_prices_is_refused_with_the_route_error(world: World) -> None:
    TicketTier.objects.filter(pk=world.open_tier).update(category_prices={world.category: "5.00"})
    args = {"slug": world.org.slug, "venue_id": world.venue, "category_id": world.category}
    result = world.mcp.call("delete_venue_price_category", {**args, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 400
    assert "ticket tiers" in result["structuredContent"]["detail"]
    assert PriceCategory.objects.filter(pk=world.category).exists()


def test_the_discount_code_notice_says_a_used_code_is_only_deactivated(world: World) -> None:
    preview = ok(world.mcp, "delete_discount_code", {"slug": world.org.slug, "code_id": world.code})
    assert "deactivated" in preview["will_happen"]
    assert preview["details"]["code"] == "SAVE10"


def test_the_venue_preview_shows_the_venue_and_its_sectors(world: World) -> None:
    preview = ok(world.mcp, "delete_venue", {"slug": world.org.slug, "venue_id": world.venue})
    assert preview["details"]["name"] == "Hall"
    assert [s["name"] for s in preview["details"]["sectors"]] == ["Floor"]


def test_the_potluck_preview_names_no_person_and_no_note(world: World) -> None:
    PotluckItem.objects.filter(pk=world.potluck_item).update(note="Bring it to Anna")
    preview = ok(world.mcp, "delete_potluck_item", {"event_id": world.open_event, "item_id": world.potluck_item})
    row = preview["details"]["items"][0]
    assert row["name"] == "Salad" and "note" not in row
    assert not {"assignee", "assignee_id", "created_by", "created_by_name"} & set(row)


def test_a_questionnaire_part_with_submitted_answers_is_refused_with_the_route_error(world: World) -> None:
    from questionnaires.models import QuestionnaireSubmission

    args = DELETE_CASES["delete_questionnaire_section"](world)
    section = QuestionnaireSection.objects.get(pk=args["section_id"])
    QuestionnaireSubmission.objects.create(
        questionnaire=section.questionnaire,
        user=world.org.owner,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )
    result = world.mcp.call("delete_questionnaire_section", {**args, "confirm": True})
    assert result["isError"] is True and result["structuredContent"]["status"] == 409
    assert QuestionnaireSection.objects.filter(pk=section.pk).exists()


def test_removing_a_logo_clears_the_image_only_after_confirm(world: World) -> None:
    args = DELETE_CASES["remove_event_logo"](world)
    assert Event.objects.get(pk=world.event).logo
    assert ok(world.mcp, "remove_event_logo", args)["preview"] is True
    assert Event.objects.get(pk=world.event).logo
    ok(world.mcp, "remove_event_logo", {**args, "confirm": True})
    assert not Event.objects.get(pk=world.event).logo


def test_every_delete_tool_has_a_case() -> None:
    from mcp_server.catalog import AREAS

    assert set(DELETE_CASES) == {tool.name for tool in AREAS["deletes"]}
    # A notice-only preview is allowed where no scoped READ route exists (series and organization tags and images).
    assert all(tools.BY_NAME[name].confirm is not None for name in DELETE_CASES), "a delete tool without a notice"


def test_tier_delete_preview_lists_the_tier_past_the_first_default_page(world: World) -> None:
    """The list route pages by 20; the preview asks for more, so the tier it deletes is in it."""
    last = None
    for n in range(25):
        last = TicketTier.objects.create(event_id=world.event, name=f"Tier {n:02d}", price=1, display_order=100 + n)
    assert last is not None
    preview = ok(world.mcp, "delete_ticket_tier", {"event_id": world.event, "tier_id": str(last.pk)})
    rows = preview["details"].get("items", preview["details"].get("results"))
    assert str(last.pk) in {str(row["id"]) for row in rows}
