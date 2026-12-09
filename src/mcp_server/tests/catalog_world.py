"""Shared setup for the MCP catalog behaviour tests: constants, the ``World`` of ids and its builder."""

import typing as t
from dataclasses import dataclass
from datetime import timedelta

from django.contrib.gis.geos import Point
from django.db.models import Model
from django.utils import timezone

from common.models.tags import TagAssignment
from events.models import (
    Announcement,
    Event,
    EventSeatOverride,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    PotluckItem,
    PriceCategory,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
)
from events.models.discount_code import DiscountCode
from events.models.misc import AdditionalResource
from events.utils.visibility_settings import ResourceVisibility
from geo.models import City
from mcp_server.tests.conftest import McpClient
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSection,
)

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
    city: str
    open_tier: str
    potluck_item: str


def build_world(mcp: McpClient, organization: Organization) -> World:
    """Create the world through the tools themselves."""
    org = organization
    org.contact_email = "organizer@example.com"
    org.contact_email_verified = True
    org.contact_method = Organization.ContactMethod.EMAIL
    org.telegram_url = "https://t.me/someone"
    org.visibility = Organization.Visibility.PUBLIC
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
    # A public event with a tier: the anonymous tier, seating and calendar reads need a row.
    open_tier = ok(
        mcp,
        "create_ticket_tier",
        {"event_id": open_event["id"], "name": "Open tier", "price": 5, "payment_method": "offline", "confirm": True},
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
    # A public resource on the open event and the series: the anonymous resource reads need a row.
    public_resource = AdditionalResource.objects.create(
        organization=org,
        resource_type=AdditionalResource.ResourceTypes.LINK,
        name="Public guide",
        link="https://example.com/public",
        visibility=ResourceVisibility.PUBLIC,
    )
    public_resource.events.add(open_event["id"])
    public_resource.event_series.add(series["id"])
    # A ticket (no campaign tag, so the "direct" bucket) for the attribution aggregates.
    Ticket.objects.create(event_id=open_event["id"], tier_id=open_tier["id"], user=org.owner, guest_name="Guest")
    # The open event gets a venue and a seated tier: the seating reads need them.
    Event.objects.filter(pk=open_event["id"]).update(venue_id=venue["id"])
    TicketTier.objects.filter(pk=open_tier["id"]).update(
        venue_id=venue["id"], sector_id=sector["id"], seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE
    )
    city, _ = City.objects.get_or_create(
        city_id=1,
        defaults={
            "name": "Vienna",
            "ascii_name": "Vienna",
            "country": "Austria",
            "iso2": "AT",
            "iso3": "AUT",
            "location": Point(16.37, 48.21),
        },
    )
    potluck_item = PotluckItem.objects.create(
        event_id=open_event["id"],
        name="Salad",
        item_type=PotluckItem.ItemTypes.FOOD,
        created_by=org.owner,
        assignee=org.owner,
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
        city=str(city.pk),
        open_tier=open_tier["id"],
        potluck_item=str(potluck_item.id),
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
        PotluckItem,
        SeriesPassTierLink,
        DiscountCode,
        Venue,
        VenueSector,
        VenueSeat,
        PriceCategory,
        TagAssignment,
        QuestionnaireSection,
        MultipleChoiceQuestion,
        FreeTextQuestion,
        FileUploadQuestion,
        OrganizationQuestionnaire,
        OrganizationQuestionnaire.events.through,
        OrganizationQuestionnaire.event_series.through,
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
