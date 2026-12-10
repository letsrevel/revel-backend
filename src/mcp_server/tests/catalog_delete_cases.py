"""Arguments for each delete tool (#1762): each case builds the thing to delete, then returns the tool arguments."""

import typing as t

from events.models import Event, SeriesPassTierLink, VenueSeat
from mcp_server.tests.catalog_world import World, ok

#: A case builds what the tool deletes (through tools or the ORM) and returns the arguments of the call.
Case = t.Callable[[World], dict[str, t.Any]]


def _tag(w: World, name: str, **path: str) -> dict[str, t.Any]:
    ok(w.mcp, name, {**path, "tags": ["music"]})
    return path


def _pass_link(w: World) -> dict[str, t.Any]:
    Event.objects.filter(pk=w.open_event).update(event_series_id=w.series)
    tier = ok(
        w.mcp,
        "create_ticket_tier",
        {"event_id": w.open_event, "name": "Link", "price": 5, "payment_method": "offline", "confirm": True},
    )
    SeriesPassTierLink.objects.create(series_pass_id=w.series_pass, event_id=w.open_event, tier_id=tier["id"])
    return {"series_id": w.series, "pass_id": w.series_pass, "event_id": w.open_event}


def _seats(w: World) -> dict[str, t.Any]:
    for label in ("A1", "A2"):
        VenueSeat.objects.create(sector_id=w.sector, label=label)
    return {"slug": w.org.slug, "venue_id": w.venue, "sector_id": w.sector, "labels": ["A1", "A2"]}


def _image(model: t.Any, pk: str, field: str) -> None:
    model.objects.filter(pk=pk).update(**{field: f"{field}/test.png"})


def _event_image(field: str) -> Case:
    def build(w: World) -> dict[str, t.Any]:
        _image(Event, w.event, field)
        return {"event_id": w.event}

    return build


def _series_image(field: str) -> Case:
    def build(w: World) -> dict[str, t.Any]:
        from events.models import EventSeries

        _image(EventSeries, w.series, field)
        return {"series_id": w.series}

    return build


def _org_image(field: str) -> Case:
    def build(w: World) -> dict[str, t.Any]:
        from events.models import Organization

        _image(Organization, str(w.org.pk), field)
        return {"slug": w.org.slug}

    return build


def _q(w: World) -> dict[str, t.Any]:
    return {"org_questionnaire_id": w.questionnaire}


def _section(w: World) -> dict[str, t.Any]:
    section = ok(w.mcp, "create_questionnaire_section", {**_q(w), "name": "Part", "order": 1})
    return {**_q(w), "section_id": section["id"]}


def _mc_question(w: World) -> dict[str, t.Any]:
    question = ok(
        w.mcp,
        "create_multiple_choice_question",
        {**_q(w), "question": "Pick", "options": [{"option": "yes", "is_correct": True, "order": 1}]},
    )
    return {**_q(w), "question_id": question["id"]}


def _mc_option(w: World) -> dict[str, t.Any]:
    question = ok(
        w.mcp,
        "create_multiple_choice_question",
        {**_q(w), "question": "Pick", "options": [{"option": "yes", "is_correct": True, "order": 1}]},
    )
    return {**_q(w), "option_id": question["options"][0]["id"]}


def _ft_question(w: World) -> dict[str, t.Any]:
    question = ok(w.mcp, "create_free_text_question", {**_q(w), "question": "Why?"})
    return {**_q(w), "question_id": question["id"]}


def _fu_question(w: World) -> dict[str, t.Any]:
    question = ok(w.mcp, "create_file_upload_question", {**_q(w), "question": "Send it"})
    return {**_q(w), "question_id": question["id"]}


def _unassign_event(w: World) -> dict[str, t.Any]:
    ok(w.mcp, "assign_questionnaire_to_event", {**_q(w), "event_id": w.event})
    return {**_q(w), "event_id": w.event}


def _unassign_series(w: World) -> dict[str, t.Any]:
    ok(w.mcp, "assign_questionnaire_to_series", {**_q(w), "series_id": w.series})
    return {**_q(w), "series_id": w.series}


DELETE_CASES: dict[str, Case] = {
    "delete_event": lambda w: {"event_id": w.event},
    "delete_event_series": lambda w: {"series_id": w.series},
    "delete_ticket_tier": lambda w: {"event_id": w.event, "tier_id": w.tier},
    "delete_series_pass": lambda w: {"series_id": w.series, "pass_id": w.series_pass},
    "remove_series_pass_tier_link": _pass_link,
    "delete_announcement": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement},
    "delete_venue": lambda w: {"slug": w.org.slug, "venue_id": w.venue},
    "delete_venue_sector": lambda w: {"slug": w.org.slug, "venue_id": w.venue, "sector_id": w.sector},
    "delete_venue_price_category": lambda w: {"slug": w.org.slug, "venue_id": w.venue, "category_id": w.category},
    "delete_venue_seats": _seats,
    "delete_discount_code": lambda w: {"slug": w.org.slug, "code_id": w.code},
    "delete_membership_plan": lambda w: {"slug": w.org.slug, "plan_id": w.plan},
    "delete_membership_tier": lambda w: {"slug": w.org.slug, "tier_id": w.mtier},
    "delete_organization_resource": lambda w: {"slug": w.org.slug, "resource_id": w.resource},
    "clear_event_tags": lambda w: _tag(w, "add_event_tags", event_id=w.event),
    "clear_event_series_tags": lambda w: _tag(w, "add_event_series_tags", series_id=w.series),
    "clear_organization_tags": lambda w: _tag(w, "add_organization_tags", slug=w.org.slug),
    "remove_event_logo": _event_image("logo"),
    "remove_event_cover_art": _event_image("cover_art"),
    "remove_series_logo": _series_image("logo"),
    "remove_series_cover_art": _series_image("cover_art"),
    "remove_organization_logo": _org_image("logo"),
    "remove_organization_cover_art": _org_image("cover_art"),
    "delete_questionnaire": _q,
    "unassign_questionnaire_from_event": _unassign_event,
    "unassign_questionnaire_from_series": _unassign_series,
    "delete_questionnaire_section": _section,
    "delete_questionnaire_mc_question": _mc_question,
    "delete_questionnaire_ft_question": _ft_question,
    "delete_questionnaire_fu_question": _fu_question,
    "delete_questionnaire_mc_option": _mc_option,
    "delete_potluck_item": lambda w: {"event_id": w.open_event, "item_id": w.potluck_item},
}
