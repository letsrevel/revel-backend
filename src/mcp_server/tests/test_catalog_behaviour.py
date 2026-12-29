"""The tool catalog against a real database: parity with REST, the drop filter, the confirm gate, a setup flow."""

import contextlib
import json
import typing as t
import uuid
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import (
    Announcement,
    Event,
    EventSeatOverride,
    EventSeries,
    MembershipTier,
    Organization,
    OrganizationMember,
    PotluckItem,
    TicketTier,
    VenueSeat,
)
from mcp_server import dispatch as mcp_dispatch
from mcp_server import tools
from mcp_server.catalog.base import COMMON_DROP, DROP_PREFIXES
from mcp_server.dispatch import DispatchResult
from mcp_server.tests.catalog_delete_cases import DELETE_CASES, GONE
from mcp_server.tests.catalog_world import NEAR_UNTIL, START, WEEKLY, World, ok, snapshot
from mcp_server.tests.conftest import ALL_SCOPES, McpClient, make_token
from mcp_server.tool import Tool
from notifications.signals import notification_requested
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db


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
    "explain_access_rules": lambda w: {"topic": "bans"},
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
    "get_public_event_by_slugs": lambda w: {"org_slug": w.org.slug, "event_slug": _slug(w.open_event)},
    "list_public_calendar": lambda w: {"year": 2030, "month": 1},
    "list_public_ticket_tiers": lambda w: {"event_id": w.open_event},
    "get_tier_seat_availability": lambda w: {"event_id": w.open_event, "tier_id": w.open_tier},
    "get_seating_chart": lambda w: {"event_id": w.open_event},
    "get_seating_availability": lambda w: {"event_id": w.open_event},
    "list_event_resources": lambda w: {"event_id": w.open_event},
    "list_public_event_series": lambda w: {},
    "get_public_event_series": lambda w: {"series_id": w.series},
    "get_public_event_series_by_slugs": lambda w: {"org_slug": w.org.slug, "series_slug": _series_slug(w.series)},
    "list_event_series_resources": lambda w: {"series_id": w.series},
    "list_public_series_passes": lambda w: {"series_id": w.series},
    "get_public_organization": lambda w: {"slug": w.org.slug},
    "list_public_membership_tiers": lambda w: {"slug": w.org.slug},
    "list_public_membership_plans": lambda w: {"slug": w.org.slug},
    "list_public_organization_resources": lambda w: {"slug": w.org.slug},
    "list_cities": lambda w: {},
    "get_city": lambda w: {"city_id": w.city},
    "list_countries": lambda w: {},
    "preview_event_cancellation_refunds": lambda w: {"event_id": w.open_event},
    "get_waitlist_settings": lambda w: {"event_id": w.event},
    "list_potluck_items": lambda w: {"event_id": w.open_event},
    "list_attendee_potluck_items": lambda w: {"event_id": w.open_event},
    "list_my_calendar": lambda w: {"year": 2030, "month": 1},
    "get_event_revenue": lambda w: {"event_id": w.open_event},
    "get_event_ticket_attribution": lambda w: {"event_id": w.open_event},
    "get_organization_ticket_attribution": lambda w: {"slug": w.org.slug},
    "get_subscription_metrics": lambda w: {"slug": w.org.slug},
}


def _slug(event_id: str) -> str:
    return str(Event.objects.get(pk=event_id).slug)


def _series_slug(series_id: str) -> str:
    return str(EventSeries.objects.get(pk=series_id).slug)


FROZEN_READS = frozenset({"get_subscription_metrics"})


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
        # ``as_of`` of the subscription metrics is the call time: freeze the clock for that tool.
        with freeze_time(timezone.now()) if tool.name in FROZEN_READS else contextlib.nullcontext():
            rest = _rest_get(tool, args, None if tool.anonymous else unbound)
            result = world.mcp.call(tool.name, args)
        if rest.status_code != 200 or "isError" in result:
            problems.append(f"{tool.name}: REST {rest.status_code}, MCP {result['structuredContent']}")
            continue
        body = rest.json()
        rows = body.get("results") if isinstance(body, dict) else body
        if isinstance(rows, list) and not rows and tool.name != "list_tags":
            problems.append(f"{tool.name}: the fixture produces no row, the parity check would be vacuous")
        expected = tools._with_version(
            tools._wrap(tools.drop_keys(rest.json(), tool.drop, tool.keep)), rest.headers.get("ETag")
        )
        if result["structuredContent"] != expected:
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


def test_my_calendar_without_arguments_matches_rest_for_the_current_month(
    world: World, verified_user: RevelUser, oauth_app: OAuthApplication
) -> None:
    """The parity case pins a month, so the no-argument default needs its own case."""
    tool = next(tl for tl in tools.TOOLS if tl.name == "list_my_calendar")
    unbound = make_token(verified_user, oauth_app, ALL_SCOPES, resource=[])
    # Frozen: both calls read the same month, and the event starts in it on any date.
    with freeze_time(timezone.now()):
        now = timezone.now()
        Event.objects.filter(pk=world.open_event).update(start=now, end=now + timedelta(hours=1))
        rest = _rest_get(tool, {}, unbound)
        result = ok(world.mcp, tool.name, {})
    assert rest.status_code == 200
    assert str(world.open_event) in json.dumps(result)
    assert result == tools._with_version(
        tools._wrap(tools.drop_keys(rest.json(), tool.drop, tool.keep)), rest.headers.get("ETag")
    )


def test_write_results_drop_person_fields_too(world: World) -> None:
    out = ok(world.mcp, "update_organization", {"slug": world.org.slug, "description": "x"})
    assert not _keys(out) & COMMON_DROP
    assert not {k for k in _keys(out) if k.startswith(DROP_PREFIXES)}, sorted(_keys(out) & COMMON_DROP)
    out = ok(world.mcp, "update_event", {"event_id": world.event, "description": "x"})
    assert "contact_email" not in _keys(out)


# --- (c) the confirm gate -------------------------------------------------------------------------------------------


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


def _seat_args(w: World, **extra: t.Any) -> dict[str, t.Any]:
    return {"slug": w.org.slug, "venue_id": w.venue, "sector_id": w.sector, **extra}


def _off_sale_seat(w: World) -> dict[str, t.Any]:
    """An inactive seat; the arguments put it on sale."""
    VenueSeat.objects.create(sector_id=w.sector, label="Z1", is_active=False)
    return _seat_args(w, label="Z1", is_active=True)


def _off_sale_seats(w: World) -> dict[str, t.Any]:
    VenueSeat.objects.create(sector_id=w.sector, label="Z2", is_active=False)
    return _seat_args(w, seats=[{"label": "Z2", "is_active": True}])


def _open_potluck_item_args(w: World) -> dict[str, t.Any]:
    Event.objects.filter(pk=w.open_event).update(potluck_open=True)
    return {"event_id": w.open_event, "name": "Cheese", "item_type": "food"}


def _free_potluck_item(w: World) -> str:
    item = PotluckItem.objects.create(
        event_id=w.open_event, name="Bread", item_type=PotluckItem.ItemTypes.FOOD, created_by=w.org.owner
    )
    return str(item.id)


CONFIRM_CASES: dict[str, t.Callable[[World], dict[str, t.Any]]] = {
    "block_seats": _blocked_seat,
    "create_venue_seats": lambda w: _seat_args(w, seats=[{"label": "N1"}]),
    "update_venue_seats": _off_sale_seats,
    "update_venue_seat": _off_sale_seat,
    "create_potluck_item": lambda w: {"event_id": w.open_event, "name": "Cheese", "item_type": "food"},
    "add_and_claim_potluck_item": _open_potluck_item_args,
    "claim_potluck_item": lambda w: {"event_id": w.open_event, "item_id": _free_potluck_item(w)},
    "unclaim_potluck_item": lambda w: {"event_id": w.open_event, "item_id": w.potluck_item},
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
    "update_waitlist_settings": lambda w: {"event_id": w.event, "waitlist_open": True},
    "update_organization": lambda w: {"slug": w.org.slug, "visibility": "public"},
    "create_organization_resource": lambda w: {
        "slug": w.org.slug,
        "name": "Public guide",
        "resource_type": "link",
        "link": "https://example.com/guide",
        "visibility": "public",
    },
    "update_organization_resource": lambda w: {
        "slug": w.org.slug,
        "resource_id": w.resource,
        "visibility": "public",
    },
    "set_questionnaire_events": lambda w: {"org_questionnaire_id": w.questionnaire, "event_ids": [w.event]},
    "set_questionnaire_series": lambda w: {"org_questionnaire_id": w.questionnaire, "event_series_ids": [w.series]},
    "send_announcement": lambda w: {"slug": w.org.slug, "announcement_id": w.announcement},
    "schedule_announcement": lambda w: {
        "slug": w.org.slug,
        "announcement_id": w.announcement,
        "scheduled_at": "2031-01-01T10:00:00Z",
    },
    **DELETE_CASES,
}


def test_every_confirm_tool_has_a_case() -> None:
    assert set(CONFIRM_CASES) == {tool.name for tool in tools.TOOLS if tool.confirm is not None}


@pytest.mark.parametrize("name", sorted(CONFIRM_CASES))
def test_confirm_gate(name: str, world: World, django_capture_on_commit_callbacks: t.Any) -> None:
    args = CONFIRM_CASES[name](world)
    rows = GONE[name](world, args) if name in GONE else None
    if rows is not None:
        assert rows.exists(), f"{name}: the case built nothing to delete"
    sent: list[t.Any] = []

    def spy(sender: t.Any, **kwargs: t.Any) -> None:
        sent.append(kwargs)

    notification_requested.connect(spy, weak=False)
    try:
        before = snapshot()
        with django_capture_on_commit_callbacks(execute=True):
            preview = world.mcp.call(name, args)
        out = preview["structuredContent"]
        assert "isError" not in preview, f"{name}: {out}"
        assert out["preview"] is True and out["will_happen"], f"{name}: no preview"
        assert out["tool"] == name
        assert snapshot() == before, f"{name}: the preview changed the database"
        assert sent == [], f"{name}: the preview dispatched a notification"
        if rows is not None:
            assert rows.exists(), f"{name}: the preview deleted something"
        with django_capture_on_commit_callbacks(execute=True):
            done = world.mcp.call(name, {**args, "confirm": True})
        assert "isError" not in done, f"{name}: {done['structuredContent']}"
        assert done["structuredContent"]["did"], f"{name}: no `did` notice"
        assert snapshot() != before, f"{name}: confirmed call changed nothing"
        if rows is not None:
            assert not rows.exists(), f"{name}: the confirmed call left the row"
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


@pytest.mark.parametrize(
    "change",
    [
        {"waitlist_open": False},
        {"waitlist_time_window": "PT24H"},
        {"waitlist_cutoff_date": "2029-12-31T10:00:00Z"},
        {"waitlist_batch_size": 0},
    ],
)
def test_every_waitlist_offer_field_needs_confirm(change: dict[str, t.Any], world: World) -> None:
    """Each of these alone can start, widen or revoke offers, so each previews and changes nothing."""
    before = snapshot()
    out = ok(world.mcp, "update_waitlist_settings", {"event_id": world.event, **change})
    assert out["preview"] is True, out
    assert snapshot() == before


def test_waitlist_lottery_mode_alone_needs_no_confirm(world: World) -> None:
    out = ok(world.mcp, "update_waitlist_settings", {"event_id": world.event, "waitlist_lottery_mode": True})
    assert "preview" not in out and out["waitlist_lottery_mode"] is True
    assert Event.objects.get(pk=world.event).waitlist_lottery_mode is True


def test_waitlist_cannot_open_on_an_event_with_a_group_tier(world: World) -> None:
    """The MCP tool reaches the same route, so the group tier and waitlist guard applies to it too (#1770)."""
    TicketTier.objects.filter(pk=world.tier).update(people_per_ticket=2)
    Event.objects.filter(pk=world.event).update(max_tickets_per_user=None)
    out = world.mcp.call("update_waitlist_settings", {"event_id": world.event, "waitlist_open": True, "confirm": True})
    assert out["isError"] is True, out
    assert "Waitlists are not supported yet" in str(out["structuredContent"])
    assert Event.objects.get(pk=world.event).waitlist_open is False


def test_cancel_event_never_refunds(world: World) -> None:
    result = world.mcp.call("cancel_event", {"event_id": world.open_event, "refund_tickets": True, "confirm": True})
    assert result["isError"] is True and "not allowed" in str(result["structuredContent"]["detail"])


def test_mcp_writes_add_no_default_tier(mcp: McpClient, organization: Organization) -> None:
    """The assistant adds its own tiers, so an MCP write never adds a "General Admission" tier (#1766)."""
    event = ok(
        mcp,
        "create_event",
        {
            "slug": organization.slug,
            "name": "Assistant event",
            "start": START,
            "event_type": "public",
            "visibility": "public",
            "requires_ticket": True,
        },
    )

    assert not TicketTier.objects.filter(event_id=event["id"]).exists()

    # A later save through another MCP tool does not add it either.
    ok(mcp, "update_event", {"event_id": event["id"], "description": "Now with a description."})
    assert not TicketTier.objects.filter(event_id=event["id"]).exists()


# --- (d) the organizer setup flow, end to end through /mcp ------------------------------------------------------


def test_setup_flow_to_a_published_event(mcp: McpClient, organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(
        visibility=Organization.Visibility.UNLISTED,  # a published public event needs a visible org (#1882)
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
    before = snapshot()
    result = limited.call(name, args_fn(world))
    assert result["isError"] is True, f"{name}: ran without {missing}"
    assert result["structuredContent"]["status"] == 403
    assert snapshot() == before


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


def test_update_event_version_guards_a_stale_write(world: World) -> None:
    """get_event returns a version; update_event refuses a stale version with 412."""
    mcp = world.mcp
    first = ok(mcp, "get_event", {"event_id": world.event})
    version = first["version"]
    assert version

    updated = ok(mcp, "update_event", {"event_id": world.event, "description": "one", "version": version})
    assert updated["version"] != version

    stale = mcp.call("update_event", {"event_id": world.event, "description": "two", "version": version})
    assert stale["isError"] is True and stale["structuredContent"]["status"] == 412

    fresh = ok(mcp, "update_event", {"event_id": world.event, "description": "three", "version": updated["version"]})
    assert fresh["version"] != updated["version"]

    unguarded = ok(mcp, "update_event", {"event_id": world.event, "description": "four"})
    assert unguarded["version"]


def test_tier_tools_show_the_vat_exemption_reason(world: World) -> None:
    """The per-tool ``keep``: the organization field of the same name is covered by the guard tests."""
    TicketTier.objects.filter(pk=world.tier).update(vat_exemption_reason="Exempt under art. 1")
    keys = _keys(ok(world.mcp, "list_ticket_tiers", {"event_id": world.event}))
    assert "vat_exemption_reason" in keys
    assert "vat_id" not in keys
    updated = ok(
        world.mcp,
        "update_ticket_tier",
        {
            "event_id": world.event,
            "tier_id": world.tier,
            "vat_exemption_reason": "Exempt under art. 2",
            "sales_paused": True,
        },
    )
    assert updated["vat_exemption_reason"] == "Exempt under art. 2"
    assert "vat_id" not in _keys(updated)
