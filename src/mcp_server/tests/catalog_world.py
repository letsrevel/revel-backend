"""Shared setup for the MCP catalog behaviour tests: constants, the ``World`` of ids and its builder."""

import typing as t
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Model
from django.utils import timezone

from events.models import (
    Announcement,
    Event,
    EventSeatOverride,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    SeriesPass,
    TicketTier,
)
from events.models.misc import AdditionalResource
from mcp_server.tests.conftest import McpClient
from questionnaires.models import MultipleChoiceOption, Questionnaire

START = "2030-01-01T10:00:00Z"
# The recurring series of the ``world`` fixture starts inside the generation window, so real occurrences exist.
NEAR_START = (timezone.now() + timedelta(days=7)).replace(microsecond=0).isoformat()
NEAR_UNTIL = (timezone.now() + timedelta(days=30)).replace(microsecond=0).isoformat()
WEEKLY = {"frequency": "weekly", "weekdays": [1], "dtstart": START}


def ok(mcp: McpClient, name: str, args: dict[str, t.Any] | None = None) -> dict[str, t.Any]:
    """Call a tool, assert it worked, return its structured result."""
    result = mcp.call(name, args or {})
    assert "isError" not in result, f"{name}: {result['structuredContent']}"
    return t.cast(dict[str, t.Any], result["structuredContent"])


@dataclass
class World:
    """Ids of a minimal organization, built through the tools themselves."""

    mcp: McpClient
    org: Organization
    event: str
    open_event: str
    tier: str
    series: str
    series_pass: str
    rec_series: str
    code: str
    questionnaire: str
    mtier: str
    plan: str
    announcement: str
    venue: str
    sector: str
    category: str
    resource: str


def build_world(mcp: McpClient, organization: Organization) -> World:
    """Create the world through the tools themselves."""
    org = organization
    org.contact_email = "organizer@example.com"
    org.contact_email_verified = True
    org.contact_method = Organization.ContactMethod.EMAIL
    org.telegram_url = "https://t.me/someone"
    org.save()
    slug = org.slug
    new_event = {"event_type": "public", "visibility": "public", "requires_ticket": True, "start": START}
    event = ok(mcp, "create_event", {"slug": slug, "name": "Draft event", **new_event})
    open_event = ok(mcp, "create_event", {"slug": slug, "name": "Open event", **new_event})
    ok(mcp, "publish_event", {"event_id": open_event["id"], "confirm": True})
    tier = ok(
        mcp,
        "create_ticket_tier",
        {"event_id": event["id"], "name": "Std", "price": 5, "payment_method": "offline", "sales_paused": True},
    )
    series = ok(mcp, "create_event_series", {"slug": slug, "name": "Series"})
    pass_ = ok(
        mcp,
        "create_series_pass",
        {
            "series_id": series["id"],
            "name": "Pass",
            "price": 5,
            "pro_rata_discount": 0,
            "payment_method": "offline",
            "confirm": True,
        },
    )
    rec = ok(
        mcp,
        "create_recurring_series",
        {
            "slug": slug,
            "event": {**new_event, "name": "Rec", "slug": "rec", "start": NEAR_START},
            "series_name": "Rec",
            "recurrence": {**WEEKLY, "dtstart": NEAR_START},
        },
    )
    code = ok(
        mcp,
        "create_discount_code",
        {"slug": slug, "discount_type": "percentage", "discount_value": 10, "code": "SAVE10"},
    )
    questionnaire = ok(
        mcp,
        "create_questionnaire",
        {"organization_id": str(org.id), "name": "Q", "min_score": 0, "evaluation_mode": "manual"},
    )
    mtier = ok(mcp, "create_membership_tier", {"slug": slug, "name": "Gold"})
    plan = ok(
        mcp,
        "create_membership_plan",
        {
            "slug": slug,
            "tier_id": mtier["id"],
            "name": "Yearly",
            "price": 10,
            "currency": "EUR",
            "payment_method": "offline",
            "confirm": True,
        },
    )
    announcement = ok(
        mcp, "create_announcement", {"slug": slug, "title": "Hi", "body": "Body", "target_all_members": True}
    )
    venue = ok(mcp, "create_venue", {"slug": slug, "name": "Hall"})
    sector = ok(mcp, "create_venue_sector", {"slug": slug, "venue_id": venue["id"], "name": "Floor"})
    category = ok(
        mcp, "create_venue_price_category", {"slug": slug, "venue_id": venue["id"], "name": "Gold", "color": "#aabbcc"}
    )
    resource = AdditionalResource.objects.create(
        organization=org,
        resource_type=AdditionalResource.ResourceTypes.LINK,
        name="Guide",
        link="https://example.com/guide",
    )
    return World(
        mcp=mcp,
        org=org,
        event=event["id"],
        open_event=open_event["id"],
        tier=tier["id"],
        series=series["id"],
        series_pass=pass_["id"],
        rec_series=rec["id"],
        code=code["id"],
        questionnaire=questionnaire["id"],
        mtier=mtier["id"],
        plan=plan["id"],
        announcement=announcement["id"],
        venue=venue["id"],
        sector=sector["id"],
        category=category["id"],
        resource=str(resource.id),
    )


def snapshot() -> list[list[dict[str, t.Any]]]:
    models: tuple[type[Model], ...] = (
        Event,
        EventSeries,
        TicketTier,
        SeriesPass,
        Questionnaire,
        MembershipTier,
        MembershipSubscriptionPlan,
        Announcement,
        Organization,
        AdditionalResource,
        EventSeatOverride,
        MultipleChoiceOption,
    )
    return [list(model._default_manager.order_by("pk").values()) for model in models]


def preview_then_confirm(w: World, name: str, args: dict[str, t.Any]) -> None:
    before = snapshot()
    preview = ok(w.mcp, name, args)
    assert preview["preview"] is True, f"{name}: no preview"
    assert snapshot() == before, f"{name}: the preview changed the database"
    done = ok(w.mcp, name, {**args, "confirm": True})
    assert "preview" not in done and done["did"]
    assert snapshot() != before, f"{name}: the confirmed call changed nothing"
