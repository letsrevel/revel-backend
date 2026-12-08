"""The tool catalog against a real database: parity with REST, the drop filter, the confirm gate, a setup flow."""

import dataclasses
import json
import typing as t
import uuid
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from django.core.cache import cache
from django.db.models import Model
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import (
    Announcement,
    Event,
    EventSeatOverride,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    SeriesPass,
    TicketTier,
    VenueSeat,
)
from events.models.misc import AdditionalResource
from mcp_server import dispatch as mcp_dispatch
from mcp_server import tools
from mcp_server.catalog.base import COMMON_DROP, DROP_PREFIXES
from mcp_server.dispatch import DispatchResult
from mcp_server.tests.conftest import ALL_SCOPES, McpClient, make_token
from mcp_server.tool import Tool
from notifications.signals import notification_requested
from oauth.models import OAuthApplication
from questionnaires.models import MultipleChoiceOption, Questionnaire

pytestmark = pytest.mark.django_db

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


@pytest.fixture
def world(mcp: McpClient, organization: Organization) -> World:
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


def _keys(data: t.Any, out: set[str] | None = None) -> set[str]:
    out = set() if out is None else out
    if isinstance(data, dict):
        for key, value in data.items():
            out.add(key)
            _keys(value, out)
    elif isinstance(data, list):
        for item in data:
            _keys(item, out)
    return out


# --- (a) parity and (b) runtime drop for EVERY read tool ----------------------------------------------------------

READ_ARGS: dict[str, t.Callable[[World], dict[str, t.Any]]] = {
    "list_my_organizations": lambda w: {},
    "list_my_event_series": lambda w: {},
    "list_tags": lambda w: {},
    "get_event": lambda w: {"event_id": w.event},
    "list_my_events": lambda w: {"include_past": True},
    "search_public_events": lambda w: {},
    "get_public_event": lambda w: {"event_id": w.open_event},
    "list_ticket_tiers": lambda w: {"event_id": w.event},
    "list_series_passes": lambda w: {"series_id": w.series},
    "list_discount_codes": lambda w: {"slug": w.org.slug},
    "get_discount_code": lambda w: {"slug": w.org.slug, "code_id": w.code},
    "get_series_detail": lambda w: {"slug": w.org.slug, "series_id": w.rec_series},
    "get_series_template_event": lambda w: {"slug": w.org.slug, "series_id": w.rec_series},
    "get_series_drift": lambda w: {"slug": w.org.slug, "series_id": w.rec_series},
    "list_questionnaires": lambda w: {},
    "get_questionnaire": lambda w: {"org_questionnaire_id": w.questionnaire},
    "preview_brand_theme": lambda w: {"slug": w.org.slug, "primary": "#aa3322", "accent": "#2233aa"},
    "list_venues": lambda w: {"slug": w.org.slug},
    "get_venue": lambda w: {"slug": w.org.slug, "venue_id": w.venue},
    "list_venue_sectors": lambda w: {"slug": w.org.slug, "venue_id": w.venue},
    "get_venue_sector": lambda w: {"slug": w.org.slug, "venue_id": w.venue, "sector_id": w.sector},
    "list_venue_price_categories": lambda w: {"slug": w.org.slug, "venue_id": w.venue},
    "list_organization_resources": lambda w: {"slug": w.org.slug},
    "get_organization_resource": lambda w: {"slug": w.org.slug, "resource_id": w.resource},
    "list_membership_tiers": lambda w: {"slug": w.org.slug},
    "list_membership_plans": lambda w: {"slug": w.org.slug},
    "list_announcements": lambda w: {"slug": w.org.slug},
    "get_announcement": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement},
    "get_announcement_recipient_count": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement},
}


def test_every_read_tool_has_a_parity_case() -> None:
    reads = {tool.name for tool in tools.TOOLS if not tool.write}
    assert set(READ_ARGS) == reads, (
        f"missing: {sorted(reads - set(READ_ARGS))}, extra: {sorted(set(READ_ARGS) - reads)}"
    )


def _rest_get(tool: Tool, args: dict[str, t.Any], token: str | None) -> t.Any:
    spec = tools._spec(tool.url_name, tool.method)
    path_kwargs = {k: str(v) for k, v in args.items() if spec.location[k] == "path"}
    query = {k: v for k, v in args.items() if spec.location[k] == "query"}
    path = reverse(f"api:{tool.url_name}", kwargs=path_kwargs)
    url = f"{path}?{urlencode(query, doseq=True)}" if query else path
    if token is None:
        return Client().get(url)
    return Client().get(url, headers={"Authorization": f"Bearer {token}"})


def test_read_tools_match_rest_minus_drop(world: World, verified_user: RevelUser, oauth_app: OAuthApplication) -> None:
    unbound = make_token(verified_user, oauth_app, ALL_SCOPES, resource=[])
    problems: list[str] = []
    dropped_seen: set[str] = set()
    for tool in (tl for tl in tools.TOOLS if not tl.write):
        args = READ_ARGS[tool.name](world)
        rest = _rest_get(tool, args, None if tool.anonymous else unbound)
        result = world.mcp.call(tool.name, args)
        if rest.status_code != 200 or "isError" in result:
            problems.append(f"{tool.name}: REST {rest.status_code}, MCP {result['structuredContent']}")
            continue
        body = rest.json()
        rows = body.get("results") if isinstance(body, dict) else body
        if isinstance(rows, list) and not rows and tool.name != "list_tags":
            problems.append(f"{tool.name}: the fixture produces no row, the parity check would be vacuous")
        expected = tools.drop_keys(rest.json(), tool.drop)
        if result["structuredContent"] != tools._wrap(expected):
            problems.append(f"{tool.name}: MCP result differs from REST minus drop")
        present = _keys(rest.json()) & tool.drop
        dropped_seen |= present
        leaked = _keys(result["structuredContent"]) & tool.drop
        if leaked:
            problems.append(f"{tool.name}: dropped fields still in the result: {sorted(leaked)}")
    assert not problems, "\n".join(problems)
    # The fixtures populate these: the runtime drop test is not vacuous.
    assert {"contact_email", "telegram_url", "created_by_name"} <= dropped_seen, sorted(dropped_seen)
    read_drops = frozenset().union(*(tl.drop for tl in tools.TOOLS if not tl.write))
    assert dropped_seen <= COMMON_DROP | read_drops


def test_write_results_drop_person_fields_too(world: World) -> None:
    out = ok(world.mcp, "update_organization", {"slug": world.org.slug, "description": "x"})
    assert not _keys(out) & COMMON_DROP
    assert not {k for k in _keys(out) if k.startswith(DROP_PREFIXES)}, sorted(_keys(out) & COMMON_DROP)
    out = ok(world.mcp, "update_event", {"event_id": world.event, "description": "x"})
    assert "contact_email" not in _keys(out)


# --- (c) the confirm gate -------------------------------------------------------------------------------------------


def _snapshot() -> list[list[dict[str, t.Any]]]:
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


def _generate(w: World) -> None:
    ok(
        w.mcp,
        "generate_series_events",
        {"slug": w.org.slug, "series_id": w.rec_series, "until": NEAR_UNTIL, "confirm": True},
    )


def _occurrence_date(w: World) -> dict[str, t.Any]:
    _generate(w)
    event = Event.objects.filter(event_series_id=uuid.UUID(w.rec_series), is_template=False).order_by("start").first()
    assert event is not None
    return {"slug": w.org.slug, "series_id": str(w.rec_series), "occurrence_date": event.start.isoformat()}


def _paused(w: World) -> dict[str, t.Any]:
    ok(w.mcp, "pause_series", {"slug": w.org.slug, "series_id": w.rec_series})
    return {"slug": w.org.slug, "series_id": w.rec_series}


def _blocked_seat(w: World) -> dict[str, t.Any]:
    """An event on a venue with one blocked seat; the arguments release that seat."""
    seat = VenueSeat.objects.create(sector_id=w.sector, label="A1")
    Event.objects.filter(pk=w.event).update(venue_id=w.venue)
    EventSeatOverride.objects.create(event_id=w.event, seat=seat, status=EventSeatOverride.OverrideStatus.HELD)
    return {"event_id": w.event, "release_seat_ids": [str(seat.id)]}


CONFIRM_CASES: dict[str, t.Callable[[World], dict[str, t.Any]]] = {
    "block_seats": _blocked_seat,
    "update_event": lambda w: {"event_id": w.event, "name": "Renamed"},
    "publish_event": lambda w: {"event_id": w.event},
    "unpublish_event": lambda w: {"event_id": w.open_event},
    "close_event": lambda w: {"event_id": w.open_event},
    "cancel_event": lambda w: {"event_id": w.open_event, "cancellation_reason": "weather"},
    "create_recurring_series": lambda w: {
        "slug": w.org.slug,
        "event": {"event_type": "public", "visibility": "public", "start": START, "name": "Auto", "slug": "auto"},
        "series_name": "Auto",
        "recurrence": WEEKLY,
        "auto_publish": True,
    },
    "generate_series_events": lambda w: {
        "slug": w.org.slug,
        "series_id": w.rec_series,
        "until": "2030-02-01T00:00:00Z",
    },
    "resume_series": _paused,
    "cancel_series_occurrence": _occurrence_date,
    "create_ticket_tier": lambda w: {"event_id": w.event, "name": "VIP", "price": 5, "payment_method": "offline"},
    "update_ticket_tier": lambda w: {"event_id": w.event, "tier_id": w.tier, "name": "Renamed tier"},
    "create_series_pass": lambda w: {
        "series_id": w.series,
        "name": "Pass 2",
        "price": 7,
        "pro_rata_discount": 0,
        "payment_method": "offline",
    },
    "update_series_pass": lambda w: {"series_id": w.series, "pass_id": w.series_pass, "name": "Pass renamed"},
    "set_questionnaire_status": lambda w: {"org_questionnaire_id": w.questionnaire, "status": "published"},
    "update_questionnaire": lambda w: {"org_questionnaire_id": w.questionnaire, "name": "Q", "min_score": 10},
    "create_membership_plan": lambda w: {
        "slug": w.org.slug,
        "tier_id": w.mtier,
        "name": "Monthly",
        "price": 3,
        "currency": "EUR",
        "payment_method": "offline",
    },
    "update_membership_plan": lambda w: {"slug": w.org.slug, "plan_id": w.plan, "name": "Yearly 2"},
    "archive_membership_plan": lambda w: {"slug": w.org.slug, "plan_id": w.plan},
    "update_announcement": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement, "body": "New body"},
    "update_series_template": lambda w: {
        "slug": w.org.slug,
        "series_id": w.rec_series,
        "propagate": "all_future",
        "name": "Renamed template",
    },
    "update_series_recurrence": lambda w: {"slug": w.org.slug, "series_id": w.rec_series, "auto_publish": True},
    "update_organization": lambda w: {"slug": w.org.slug, "visibility": "public"},
    "update_organization_resource": lambda w: {
        "slug": w.org.slug,
        "resource_id": w.resource,
        "visibility": "public",
    },
    "send_announcement": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement},
    "schedule_announcement": lambda w: {
        "slug": w.org.slug,
        "announcement_id": w.announcement,
        "scheduled_at": "2031-01-01T10:00:00Z",
    },
}


def test_every_confirm_tool_has_a_case() -> None:
    assert set(CONFIRM_CASES) == {tool.name for tool in tools.TOOLS if tool.confirm is not None}


@pytest.mark.parametrize("name", sorted(CONFIRM_CASES))
def test_confirm_gate(name: str, world: World, django_capture_on_commit_callbacks: t.Any) -> None:
    args = CONFIRM_CASES[name](world)
    sent: list[t.Any] = []

    def spy(sender: t.Any, **kwargs: t.Any) -> None:
        sent.append(kwargs)

    notification_requested.connect(spy, weak=False)
    try:
        before = _snapshot()
        with django_capture_on_commit_callbacks(execute=True):
            preview = world.mcp.call(name, args)
        out = preview["structuredContent"]
        assert "isError" not in preview, f"{name}: {out}"
        assert out["preview"] is True and out["will_happen"], f"{name}: no preview"
        assert out["tool"] == name
        assert _snapshot() == before, f"{name}: the preview changed the database"
        assert sent == [], f"{name}: the preview dispatched a notification"
        with django_capture_on_commit_callbacks(execute=True):
            done = world.mcp.call(name, {**args, "confirm": True})
        assert "isError" not in done, f"{name}: {done['structuredContent']}"
        assert done["structuredContent"]["did"], f"{name}: no `did` notice"
        assert _snapshot() != before, f"{name}: confirmed call changed nothing"
    finally:
        notification_requested.disconnect(spy)


def test_cancel_series_occurrence_cancels_a_real_occurrence_only_when_confirmed(world: World) -> None:
    args = _occurrence_date(world)
    occurrence = Event.objects.filter(event_series_id=uuid.UUID(world.rec_series), is_template=False).order_by("start")[
        0
    ]
    status = occurrence.status
    assert status != Event.EventStatus.CANCELLED
    preview = ok(world.mcp, "cancel_series_occurrence", args)
    assert preview["preview"] is True
    occurrence.refresh_from_db()
    assert occurrence.status == status
    ok(world.mcp, "cancel_series_occurrence", {**args, "confirm": True})
    occurrence.refresh_from_db()
    assert occurrence.status == Event.EventStatus.CANCELLED


def _make_member(revel_user_factory: t.Any, world: World) -> None:
    member = revel_user_factory(
        username="zelda.member@secret-example.org",
        email="zelda.member@secret-example.org",
        first_name="Zeldaaa",
        last_name="Quuxington",
    )
    OrganizationMember.objects.create(organization=world.org, user=member)


def _assert_no_person(out: dict[str, t.Any]) -> None:
    text = json.dumps(out)
    for needle in ("zelda.member", "secret-example", "Zeldaaa", "Quuxington", "created_by_name"):
        assert needle not in text, f"preview names a person: {needle}"


@pytest.mark.parametrize("name", ["send_announcement", "schedule_announcement"])
def test_announcement_preview_has_the_count_and_the_audience_for_a_tier(
    name: str, world: World, revel_user_factory: t.Any
) -> None:
    _make_member(revel_user_factory, world)
    Announcement.objects.filter(pk=world.announcement).update(target_all_members=False)
    Announcement.objects.get(pk=world.announcement).target_tiers.add(MembershipTier.objects.get(pk=world.mtier))
    args = {"slug": world.org.slug, "announcement_id": world.announcement}
    if name == "schedule_announcement":
        args["scheduled_at"] = "2031-01-01T10:00:00Z"
    out = ok(world.mcp, name, args)
    assert out["preview"] is True
    details = out["details"]
    assert details["count"] == 0
    audience = details["audience"]
    assert audience["title"] == "Hi"
    assert audience["target_tiers"] == ["Gold"]
    assert audience["target_all_members"] is False and audience["target_staff_only"] is False
    assert audience["event_name"] is None
    _assert_no_person(out)


def test_announcement_preview_has_the_count_and_the_audience_for_an_event(
    world: World, revel_user_factory: t.Any
) -> None:
    _make_member(revel_user_factory, world)
    Announcement.objects.filter(pk=world.announcement).update(event_id=world.event, target_all_members=False)
    out = ok(world.mcp, "send_announcement", {"slug": world.org.slug, "announcement_id": world.announcement})
    audience = out["details"]["audience"]
    assert audience["event_name"] == "Draft event"
    assert audience["target_tiers"] == []
    assert isinstance(out["details"]["count"], int)
    _assert_no_person(out)


def test_announcement_preview_fails_closed_when_one_read_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A preview that lost its recipient count is an error, never a normal-looking preview."""
    real = mcp_dispatch.dispatch

    def fake(request: t.Any, *, url_name: str, **kwargs: t.Any) -> DispatchResult:
        if url_name == "get_announcement_recipient_count":
            return DispatchResult(403, {"detail": "Nope."})
        return real(request, url_name=url_name, **kwargs)

    monkeypatch.setattr("mcp_server.tools.dispatch", fake)
    out = world.mcp.call("send_announcement", {"slug": world.org.slug, "announcement_id": world.announcement})
    assert out.get("isError") is True
    assert out["structuredContent"] == {"status": 403, "detail": "Nope."}


def test_announcement_preview_for_all_members_counts_them(world: World, revel_user_factory: t.Any) -> None:
    _make_member(revel_user_factory, world)
    out = ok(world.mcp, "send_announcement", {"slug": world.org.slug, "announcement_id": world.announcement})
    assert out["details"]["count"] == 1
    assert out["details"]["audience"]["target_all_members"] is True
    _assert_no_person(out)


@pytest.mark.parametrize(
    ("name", "args_fn"),
    [
        ("update_event", lambda w: {"event_id": w.event, "description": "More words"}),
        ("update_ticket_tier", lambda w: {"event_id": w.event, "tier_id": w.tier, "sales_paused": True}),
        (
            "create_recurring_series",
            lambda w: {
                "slug": w.org.slug,
                "event": {
                    "event_type": "public",
                    "visibility": "public",
                    "start": START,
                    "name": "Quiet",
                    "slug": "quiet",
                },
                "series_name": "Quiet",
                "recurrence": WEEKLY,
            },
        ),
        ("set_questionnaire_status", lambda w: {"org_questionnaire_id": w.questionnaire, "status": "ready"}),
    ],
)
def test_conditional_confirm_tools_skip_the_gate_when_nothing_goes_public(
    name: str, args_fn: t.Callable[[World], dict[str, t.Any]], world: World
) -> None:
    out = ok(world.mcp, name, args_fn(world))
    assert "preview" not in out, f"{name}: asked for confirmation although nothing is notified"
    assert "did" not in out


def test_cancel_event_never_refunds(world: World) -> None:
    result = world.mcp.call("cancel_event", {"event_id": world.open_event, "refund_tickets": True, "confirm": True})
    assert result["isError"] is True and "not allowed" in str(result["structuredContent"]["detail"])


# --- (d) the organizer setup flow, end to end through /mcp ------------------------------------------------------


def test_setup_flow_to_a_published_event(mcp: McpClient, organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id="acct_test",
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
        platform_fee_percent=0,
        platform_fee_fixed=0,
    )
    slug = organization.slug
    refused = mcp.call(
        "create_event",
        {
            "slug": slug,
            "name": "Flow",
            "start": START,
            "event_type": "public",
            "visibility": "public",
            "status": "open",
        },
    )
    assert refused["isError"] is True and refused["structuredContent"]["status"] == 422
    event = ok(
        mcp,
        "create_event",
        {
            "slug": slug,
            "name": "Flow",
            "start": START,
            "event_type": "public",
            "visibility": "public",
            "requires_ticket": True,
        },
    )
    assert event["status"] == "draft"
    event_id = event["id"]

    low = mcp.call(
        "create_ticket_tier",
        {"event_id": event_id, "name": "Online", "payment_method": "online", "price": 0.5, "confirm": True},
    )
    assert low["isError"] is True and "Minimum price" in str(low["structuredContent"]["detail"])
    tier = ok(
        mcp,
        "create_ticket_tier",
        {"event_id": event_id, "name": "Online", "payment_method": "online", "price": 5, "confirm": True},
    )
    assert tier["price"] in {"5", "5.00"}

    questionnaire = ok(
        mcp,
        "create_questionnaire",
        {"organization_id": str(organization.id), "name": "Intake", "min_score": 0, "evaluation_mode": "manual"},
    )
    qid = questionnaire["id"]
    section = ok(mcp, "create_questionnaire_section", {"org_questionnaire_id": qid, "name": "About you"})
    question = ok(
        mcp,
        "create_free_text_question",
        {"org_questionnaire_id": qid, "section_id": section["id"], "question": "Why do you come?"},
    )
    assert question["question"] == "Why do you come?"
    ok(mcp, "assign_questionnaire_to_event", {"org_questionnaire_id": qid, "event_id": event_id})
    ok(mcp, "set_questionnaire_status", {"org_questionnaire_id": qid, "status": "ready"})

    preview = ok(mcp, "publish_event", {"event_id": event_id})
    assert preview["preview"] is True
    assert Event.objects.get(pk=event_id).status == Event.EventStatus.DRAFT
    published = ok(mcp, "publish_event", {"event_id": event_id, "confirm": True})
    assert published["status"] == "open"
    assert Event.objects.get(pk=event_id).status == Event.EventStatus.OPEN


# --- (e) scope refusals come from the route ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "missing", "args_fn"),
    [
        ("update_organization", "org:settings", lambda w: {"slug": w.org.slug, "description": "Nope"}),
        (
            "create_membership_plan",
            "org:members",
            lambda w: {
                "slug": w.org.slug,
                "tier_id": w.mtier,
                "name": "N",
                "price": 1,
                "currency": "EUR",
                "payment_method": "offline",
                "confirm": True,
            },
        ),
        (
            "create_ticket_tier",
            "org:tickets",
            lambda w: {"event_id": w.event, "name": "N", "price": 1, "payment_method": "offline", "confirm": True},
        ),
    ],
)
def test_missing_scope_is_a_403_from_the_route(
    name: str,
    missing: str,
    args_fn: t.Callable[[World], dict[str, t.Any]],
    world: World,
    verified_user: RevelUser,
    oauth_app: OAuthApplication,
) -> None:
    scopes = " ".join(s for s in ALL_SCOPES.split() if s != missing)
    limited = McpClient(make_token(verified_user, oauth_app, scopes))
    before = _snapshot()
    result = limited.call(name, args_fn(world))
    assert result["isError"] is True, f"{name}: ran without {missing}"
    assert result["structuredContent"]["status"] == 403
    assert _snapshot() == before


# --- (f) the write switch -------------------------------------------------------------------------------------------


def test_write_switch_hides_every_write_tool(settings: Settings, mcp: McpClient) -> None:
    cache.clear()
    settings.MCP_WRITE_TOOLS = False
    names = {tool["name"] for tool in mcp.rpc("tools/list")["result"]["tools"]}
    assert names == {tool.name for tool in tools.TOOLS if not tool.write}
    assert all(not tool.write for tool in tools.TOOLS if tool.name in names)
    settings.MCP_WRITE_TOOLS = True
    names = {tool["name"] for tool in mcp.rpc("tools/list")["result"]["tools"]}
    assert names == {tool.name for tool in tools.TOOLS}
    assert len(names) == len(tools.TOOLS)


# --- (g) later review rounds: confirm gaps, organization profile, URL quoting ------------------------------------


def _preview_then_confirm(w: World, name: str, args: dict[str, t.Any]) -> None:
    before = _snapshot()
    preview = ok(w.mcp, name, args)
    assert preview["preview"] is True, f"{name}: no preview"
    assert _snapshot() == before, f"{name}: the preview changed the database"
    done = ok(w.mcp, name, {**args, "confirm": True})
    assert "preview" not in done and done["did"]
    assert _snapshot() != before, f"{name}: the confirmed call changed nothing"


def test_org_visibility_public_needs_confirm_but_a_description_does_not(world: World) -> None:
    slug = world.org.slug
    plain = ok(world.mcp, "update_organization", {"slug": slug, "description": "Just words"})
    assert "preview" not in plain
    assert Organization.objects.get(pk=world.org.pk).description == "Just words"
    Organization.objects.filter(pk=world.org.pk).update(visibility=Organization.Visibility.PRIVATE)
    _preview_then_confirm(world, "update_organization", {"slug": slug, "visibility": "public"})
    assert Organization.objects.get(pk=world.org.pk).visibility == Organization.Visibility.PUBLIC
    quiet = ok(world.mcp, "update_organization", {"slug": slug, "visibility": "members-only"})
    assert "preview" not in quiet


def test_org_contact_method_email_needs_confirm(world: World) -> None:
    """``contact_method=email`` publishes the contact mailbox in public payloads (review R2-4)."""
    Organization.objects.filter(pk=world.org.pk).update(
        contact_email="org-contact@example.org",
        contact_email_verified=True,
        contact_method=Organization.ContactMethod.NONE,
    )
    _preview_then_confirm(world, "update_organization", {"slug": world.org.slug, "contact_method": "email"})
    assert Organization.objects.get(pk=world.org.pk).contact_method == Organization.ContactMethod.EMAIL


def test_org_confirm_notices_are_separate(world: World) -> None:
    from mcp_server.catalog.organization import CONTACT_NOTICE, VISIBLE_NOTICE

    slug = world.org.slug
    Organization.objects.filter(pk=world.org.pk).update(visibility=Organization.Visibility.PRIVATE)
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
    before = _snapshot()
    preview = ok(world.mcp, "update_announcement", args)
    assert preview["preview"] is True and "details" in preview
    assert _snapshot() == before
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
    _preview_then_confirm(world, "update_announcement", args)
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
    _preview_then_confirm(world, "update_series_template", {**base, "visibility": "private"})
    _preview_then_confirm(
        world, "update_series_template", {**base, "propagate": "future_unmodified", "visibility": "private"}
    )


def test_series_recurrence_auto_publish_needs_confirm(world: World) -> None:
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    _preview_then_confirm(world, "update_series_recurrence", {**base, "auto_publish": True})


def test_series_window_change_on_an_auto_publishing_series_needs_confirm(world: World) -> None:
    """With auto_publish already on, a wider window makes the next run create OPEN occurrences and notify."""
    EventSeries.objects.filter(pk=world.rec_series).update(auto_publish=True)
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    before = _snapshot()
    preview = ok(world.mcp, "update_series_recurrence", {**base, "generation_window_weeks": 12})
    assert preview["preview"] is True and "auto-publishes" in preview["will_happen"]
    assert _snapshot() == before
    assert EventSeries.objects.get(pk=world.rec_series).generation_window_weeks == 8
    done = ok(world.mcp, "update_series_recurrence", {**base, "generation_window_weeks": 12, "confirm": True})
    assert "preview" not in done
    assert EventSeries.objects.get(pk=world.rec_series).generation_window_weeks == 12


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_auto_publish_gate_fails_closed_on_lenient_truthy_values(world: World, value: t.Any) -> None:
    """The route parses "true"/1 as True, so the gate must not let them skip the preview (review R2-2)."""
    base = {"slug": world.org.slug, "series_id": world.rec_series}
    before = _snapshot()
    preview = ok(world.mcp, "update_series_recurrence", {**base, "auto_publish": value})
    assert preview["preview"] is True
    assert _snapshot() == before
    assert "preview" not in ok(world.mcp, "update_series_recurrence", {**base, "auto_publish": False})


def test_resource_visibility_needs_confirm_but_a_name_does_not(world: World) -> None:
    base = {"slug": world.org.slug, "resource_id": world.resource}
    assert "preview" not in ok(world.mcp, "update_organization_resource", {**base, "name": "Guide 2"})
    _preview_then_confirm(world, "update_organization_resource", {**base, "display_on_organization_page": False})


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
    _preview_then_confirm(world, "update_series_template", {**base, "event_type": "public"})
    _preview_then_confirm(world, "update_series_template", {**base, "propagate": "all_future", "event_type": "public"})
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
