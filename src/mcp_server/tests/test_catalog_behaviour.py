"""The tool catalog against a real database: parity with REST, the drop filter, the confirm gate, a setup flow."""

import typing as t
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode

import pytest
from django.core.cache import cache
from django.db.models import Model
from django.test.client import Client
from django.urls import reverse
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import (
    Announcement,
    Event,
    EventSeries,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    SeriesPass,
    TicketTier,
)
from events.models.misc import AdditionalResource
from mcp_server import tools
from mcp_server.catalog.base import COMMON_DROP
from mcp_server.tests.conftest import ALL_SCOPES, McpClient, make_token
from mcp_server.tool import Tool
from notifications.signals import notification_requested
from oauth.models import OAuthApplication
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

START = "2030-01-01T10:00:00Z"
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
            "event": {**new_event, "name": "Rec", "slug": "rec"},
            "series_name": "Rec",
            "recurrence": WEEKLY,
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
    assert dropped_seen <= COMMON_DROP


def test_write_results_drop_person_fields_too(world: World) -> None:
    out = ok(world.mcp, "update_organization", {"slug": world.org.slug, "visibility": "public"})
    assert not _keys(out) & COMMON_DROP, sorted(_keys(out) & COMMON_DROP)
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
    )
    return [list(model._default_manager.order_by("pk").values()) for model in models]


def _generate(w: World) -> None:
    ok(
        w.mcp,
        "generate_series_events",
        {"slug": w.org.slug, "series_id": w.rec_series, "until": "2030-02-01T00:00:00Z", "confirm": True},
    )


def _occurrence_date(w: World) -> dict[str, t.Any]:
    _generate(w)
    event = Event.objects.filter(event_series_id=uuid.UUID(w.rec_series)).order_by("start").first()
    assert event is not None
    return {"slug": w.org.slug, "series_id": str(w.rec_series), "occurrence_date": event.start.isoformat()}


def _paused(w: World) -> dict[str, t.Any]:
    ok(w.mcp, "pause_series", {"slug": w.org.slug, "series_id": w.rec_series})
    return {"slug": w.org.slug, "series_id": w.rec_series}


CONFIRM_CASES: dict[str, t.Callable[[World], dict[str, t.Any]]] = {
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


def test_announcement_preview_has_the_count_only(world: World, verified_user: RevelUser) -> None:
    Announcement.objects.filter(pk=world.announcement).update(target_all_members=True)
    out = ok(world.mcp, "send_announcement", {"slug": world.org.slug, "announcement_id": world.announcement})
    assert out["preview"] is True
    assert out["details"] == {"count": 0}
    text = str(out)
    assert verified_user.email not in text and "@" not in text.replace("@context", ""), "preview names a person"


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
        ("update_organization", "org:settings", lambda w: {"slug": w.org.slug, "visibility": "public"}),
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
