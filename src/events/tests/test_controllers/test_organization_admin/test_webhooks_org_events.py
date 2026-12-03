"""Tests for the organization webhook flag, the summary and attendee-name fields, and the objection (#1683)."""

import datetime
import typing as t
from unittest.mock import patch
from uuid import uuid4

import orjson
import pytest
from django.contrib.gis.geos import Point
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization
from geo.models import City
from webhooks.attendee_names import may_share_attendee_name
from webhooks.models import AttendeeNameObjection, Destination
from webhooks.service.attendee_names import organization_shares_attendee_names
from webhooks.tests.helpers import make_destination

pytestmark = pytest.mark.django_db

JSON = "application/json"
DISCORD_URL = "https://discord.com/api/webhooks/111/SECRETTOKEN123"
TERMS = "2026-12"
NOTICE_SINCE = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)


@pytest.fixture(autouse=True)
def _settings(settings: t.Any) -> None:
    settings.DISABLE_THROTTLING = True
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION = TERMS
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = NOTICE_SINCE


@pytest.fixture
def base(organization: Organization) -> str:
    return f"/api/organization-admin/{organization.slug}/webhooks"


@pytest.fixture
def destination(organization: Organization) -> Destination:
    return make_destination(Destination.Scope.ORGANIZATION, organization, event_types=["ticket.sold"])


def _org_destinations() -> t.Any:
    """Organization destinations only: migration 0003 can leave operator rows from a local env."""
    return Destination.objects.filter(scope=Destination.Scope.ORGANIZATION)


def _body(**extra: t.Any) -> dict[str, t.Any]:
    return {"name": "n", "credentials": {"provider": "discord", "url": DISCORD_URL}, **extra}


def _post(client: Client, url: str, body: dict[str, t.Any]) -> t.Any:
    return client.post(url, data=orjson.dumps(body), content_type=JSON)


def _patch(client: Client, url: str, body: dict[str, t.Any]) -> t.Any:
    return client.patch(url, data=orjson.dumps(body), content_type=JSON)


# --- feature flag -------------------------------------------------------------------------------------------


def _routes(dest_id: t.Any) -> list[tuple[str, str, dict[str, t.Any] | None]]:
    d = f"/destinations/{dest_id}"
    return [
        ("get", "/event-types", None),
        ("get", "/attendee-names-terms", None),
        ("get", "/destinations", None),
        ("post", "/destinations", _body()),
        ("get", d, None),
        ("patch", d, {"name": "x"}),
        ("delete", d, None),
        ("post", f"{d}/enable", None),
        ("post", f"{d}/disable", None),
        ("post", f"{d}/test", None),
        ("get", f"{d}/deliveries", None),
    ]


@pytest.mark.parametrize("index", range(11))
def test_flag_off_every_route_is_404(
    organization_owner_client: Client, settings: t.Any, base: str, destination: Destination, index: int
) -> None:
    settings.WEBHOOKS_ORG_ENABLED = False
    method, suffix, body = _routes(destination.pk)[index]
    kwargs: dict[str, t.Any] = {"content_type": JSON}
    if body is not None:
        kwargs["data"] = orjson.dumps(body)
    response = getattr(organization_owner_client, method)(base + suffix, **kwargs)
    assert response.status_code == 404, response.content
    assert response.json()["code"] == "org_webhooks_disabled"
    assert Destination.objects.filter(pk=destination.pk).exists()


def test_flag_off_creates_nothing(organization_owner_client: Client, settings: t.Any, base: str) -> None:
    settings.WEBHOOKS_ORG_ENABLED = False
    assert _post(organization_owner_client, f"{base}/destinations", _body()).status_code == 404
    assert not _org_destinations().exists()


# --- terms endpoint -----------------------------------------------------------------------------------------


def test_terms_endpoint(organization_owner_client: Client, settings: t.Any, base: str) -> None:
    assert organization_owner_client.get(f"{base}/attendee-names-terms").json() == {"version": TERMS, "available": True}
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = None
    assert organization_owner_client.get(f"{base}/attendee-names-terms").json()["available"] is False


# --- summary fields and timezone ----------------------------------------------------------------------------


def test_create_defaults(organization_owner_client: Client, settings: t.Any, base: str) -> None:
    settings.TIME_ZONE = "Asia/Tokyo"
    data = _post(organization_owner_client, f"{base}/destinations", _body()).json()
    assert data["summary_cadence"] == "off"
    assert data["summary_hour"] == 8
    assert data["timezone"] == "Asia/Tokyo"
    assert data["send_empty_summary"] is False
    assert data["include_attendee_names"] is False
    assert data["attendee_names_enabled_at"] is None


def test_create_timezone_defaults_to_city_timezone(
    organization_owner_client: Client, organization: Organization, base: str
) -> None:
    organization.city = City.objects.create(
        name="Berlin",
        ascii_name="Berlin",
        country="Germany",
        iso2="DE",
        iso3="DEU",
        city_id=910002,
        location=Point(13.40, 52.52),
        population=3600000,
        timezone="Europe/Berlin",
    )
    organization.save(update_fields=["city"])
    data = _post(organization_owner_client, f"{base}/destinations", _body()).json()
    assert data["timezone"] == "Europe/Berlin"


def test_create_with_summary_fields(organization_owner_client: Client, base: str) -> None:
    body = _body(summary_cadence="daily", summary_hour=19, timezone="America/New_York", send_empty_summary=True)
    data = _post(organization_owner_client, f"{base}/destinations", body).json()
    assert (data["summary_cadence"], data["summary_hour"], data["timezone"], data["send_empty_summary"]) == (
        "daily",
        19,
        "America/New_York",
        True,
    )


@pytest.mark.parametrize("extra", [{"timezone": "Mars/Base"}, {"summary_hour": 24}, {"summary_cadence": "hourly"}])
def test_create_invalid_summary_fields_are_422(
    organization_owner_client: Client, base: str, extra: dict[str, t.Any]
) -> None:
    assert _post(organization_owner_client, f"{base}/destinations", _body(**extra)).status_code == 422
    assert not _org_destinations().exists()


def test_update_summary_fields_and_leave_others(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    response = _patch(
        organization_owner_client,
        f"{base}/destinations/{destination.pk}",
        {"summary_cadence": "weekly", "summary_hour": 7, "timezone": "UTC", "send_empty_summary": True},
    )
    assert response.status_code == 200, response.content
    destination.refresh_from_db()
    assert (destination.summary_cadence, destination.summary_hour, destination.timezone) == ("weekly", 7, "UTC")
    assert destination.send_empty_summary is True
    assert destination.name == "d"
    _patch(organization_owner_client, f"{base}/destinations/{destination.pk}", {"name": "renamed"})
    destination.refresh_from_db()
    assert (destination.summary_cadence, destination.summary_hour) == ("weekly", 7)


@pytest.mark.parametrize("extra", [{"timezone": "Nope/Zone"}, {"summary_hour": 24}])
def test_update_invalid_fields_are_422(
    organization_owner_client: Client, base: str, destination: Destination, extra: dict[str, t.Any]
) -> None:
    assert _patch(organization_owner_client, f"{base}/destinations/{destination.pk}", extra).status_code == 422


# --- attendee names opt-in ----------------------------------------------------------------------------------


def test_names_refused_without_terms_version(organization_owner_client: Client, base: str) -> None:
    response = _post(organization_owner_client, f"{base}/destinations", _body(include_attendee_names=True))
    assert response.status_code == 400
    assert response.json()["code"] == "attendee_names_terms_required"
    assert not _org_destinations().exists()


def test_names_refused_with_stale_terms_version(organization_owner_client: Client, base: str) -> None:
    body = _body(include_attendee_names=True, accept_attendee_names_terms_version="2025-01")
    response = _post(organization_owner_client, f"{base}/destinations", body)
    assert response.status_code == 400
    assert response.json()["code"] == "attendee_names_terms_required"


def test_names_refused_while_notice_is_not_live(organization_owner_client: Client, settings: t.Any, base: str) -> None:
    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = None
    body = _body(include_attendee_names=True, accept_attendee_names_terms_version=TERMS)
    response = _post(organization_owner_client, f"{base}/destinations", body)
    assert response.status_code == 400
    assert response.json()["code"] == "attendee_names_unavailable"
    assert not _org_destinations().exists()


def test_names_accepted_on_create_stamps_the_opt_in(
    organization_owner_client: Client, organization_owner_user: RevelUser, base: str
) -> None:
    body = _body(include_attendee_names=True, accept_attendee_names_terms_version=TERMS)
    response = _post(organization_owner_client, f"{base}/destinations", body)
    assert response.status_code == 201, response.content
    data = response.json()
    assert data["include_attendee_names"] is True
    assert data["attendee_names_enabled_at"] is not None
    assert data["attendee_names_terms_version"] == TERMS
    assert "attendee_names_enabled_by" not in data
    assert "credentials" not in data
    assert "SECRETTOKEN123" not in response.content.decode()
    destination = _org_destinations().get()
    assert destination.include_pii is True
    assert destination.attendee_names_enabled_by == organization_owner_user


def test_names_update_off_then_on(
    organization_owner_client: Client, organization_owner_user: RevelUser, base: str, destination: Destination
) -> None:
    url = f"{base}/destinations/{destination.pk}"
    assert _patch(organization_owner_client, url, {"include_attendee_names": True}).status_code == 400
    accept = {"include_attendee_names": True, "accept_attendee_names_terms_version": TERMS}
    ok = _patch(organization_owner_client, url, accept)
    assert ok.status_code == 200, ok.content
    destination.refresh_from_db()
    stamp = destination.attendee_names_enabled_at
    assert destination.include_pii is True and stamp is not None
    assert destination.attendee_names_enabled_by == organization_owner_user

    # True again keeps the original stamp, even without the terms version.
    assert _patch(organization_owner_client, url, {"include_attendee_names": True}).status_code == 200
    destination.refresh_from_db()
    assert destination.attendee_names_enabled_at == stamp

    off = _patch(organization_owner_client, url, {"include_attendee_names": False})
    assert off.status_code == 200
    assert off.json()["include_attendee_names"] is False
    reloaded = Destination.objects.get(pk=destination.pk)  # a new name: mypy keeps the narrowed include_pii
    assert reloaded.include_pii is False
    assert reloaded.attendee_names_enabled_at is None


def test_terms_bump_pauses_names_and_reaccept_resumes(
    organization_owner_client: Client,
    organization_owner_user: RevelUser,
    settings: t.Any,
    base: str,
    organization: Organization,
    destination: Destination,
) -> None:
    url = f"{base}/destinations/{destination.pk}"
    accept = {"include_attendee_names": True, "accept_attendee_names_terms_version": TERMS}
    assert _patch(organization_owner_client, url, accept).json()["attendee_names_terms_current"] is True
    destination.refresh_from_db()
    first_stamp = destination.attendee_names_enabled_at
    payload = {"registered_at": timezone.now().isoformat(), "user_id": str(organization_owner_user.pk)}
    assert may_share_attendee_name(destination, payload) is True

    settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION = "2027-01"
    paused = organization_owner_client.get(f"{base}/destinations/{destination.pk}").json()
    assert paused["include_attendee_names"] is True
    assert paused["attendee_names_terms_current"] is False
    assert may_share_attendee_name(destination, payload) is False
    assert organization_shares_attendee_names(organization.pk) is False

    # A stale version is refused and changes nothing.
    stale = _patch(organization_owner_client, url, {**accept, "accept_attendee_names_terms_version": TERMS})
    assert stale.status_code == 400
    assert stale.json()["code"] == "attendee_names_terms_required"
    destination.refresh_from_db()
    assert destination.attendee_names_enabled_at == first_stamp

    # The current version re-stamps the acceptance even though names are on.
    again = _patch(organization_owner_client, url, {**accept, "accept_attendee_names_terms_version": "2027-01"})
    assert again.status_code == 200, again.content
    assert again.json()["attendee_names_terms_current"] is True
    destination.refresh_from_db()
    assert destination.attendee_names_terms_version == "2027-01"
    assert first_stamp is not None and destination.attendee_names_enabled_at is not None
    assert destination.attendee_names_enabled_at > first_stamp
    later = {"registered_at": timezone.now().isoformat(), "user_id": str(organization_owner_user.pk)}
    assert may_share_attendee_name(destination, later) is True
    assert organization_shares_attendee_names(organization.pk) is True


# --- objection ----------------------------------------------------------------------------------------------

OBJECTION_URL = "/api/me/attendee-name-sharing"


def _user_client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def test_objection_round_trip(member_user: RevelUser) -> None:
    client = _user_client(member_user)
    assert client.get(OBJECTION_URL).json() == {"shared": True}
    assert client.put(OBJECTION_URL, data={"shared": False}, content_type=JSON).json() == {"shared": False}
    assert AttendeeNameObjection.objects.filter(user=member_user).count() == 1
    assert client.get(OBJECTION_URL).json() == {"shared": False}
    # Repeating the objection is idempotent.
    assert client.put(OBJECTION_URL, data={"shared": False}, content_type=JSON).status_code == 200
    assert AttendeeNameObjection.objects.filter(user=member_user).count() == 1
    assert client.put(OBJECTION_URL, data={"shared": True}, content_type=JSON).json() == {"shared": True}
    assert not AttendeeNameObjection.objects.filter(user=member_user).exists()
    assert client.get(OBJECTION_URL).json() == {"shared": True}


def test_objection_is_not_behind_the_org_flag(member_user: RevelUser, settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = False
    assert _user_client(member_user).get(OBJECTION_URL).status_code == 200


def test_objection_requires_login(client: Client) -> None:
    assert client.get(OBJECTION_URL).status_code == 401
    assert client.put(OBJECTION_URL, data={"shared": False}, content_type=JSON).status_code == 401


def test_objection_is_session_only() -> None:
    from api.api import api  # noqa: PLC0415
    from common.authentication import ScopedJWTAuth  # noqa: PLC0415
    from oauth.tests.test_scope_coverage import APP_TOKEN_CONTROLLERS, ROUTES  # noqa: PLC0415
    from webhooks.controllers import AttendeeNameSharingController  # noqa: PLC0415

    assert api is not None
    assert "AttendeeNameSharingController" not in APP_TOKEN_CONTROLLERS
    routes = [r for r in ROUTES if r.controller is AttendeeNameSharingController]
    assert len(routes) == 2
    assert not any(isinstance(r.auth, ScopedJWTAuth) for r in routes)


# --- per-event exposure -------------------------------------------------------------------------------------


def _shared(client: Client, event: Event) -> bool:
    response = client.get(reverse("api:get_event", kwargs={"event_id": event.pk}))
    assert response.status_code == 200
    return bool(response.json()["attendee_names_shared"])


def _names_destination(organization: Organization, **kwargs: t.Any) -> Destination:
    fields: dict[str, t.Any] = {
        "event_types": ["ticket.sold"],
        "include_pii": True,
        "attendee_names_enabled_at": timezone.now(),
        "attendee_names_terms_version": TERMS,
    }
    fields.update(kwargs)
    return make_destination(Destination.Scope.ORGANIZATION, organization, **fields)


def test_attendee_names_shared_true(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _names_destination(organization)
    assert _shared(organization_owner_client, event) is True


def test_attendee_names_shared_false_without_destination(organization_owner_client: Client, event: Event) -> None:
    assert _shared(organization_owner_client, event) is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"enabled": False},
        {"include_pii": False},
        {"attendee_names_enabled_at": None},
        {"attendee_names_terms_version": "2025-01"},
        {"event_types": ["payment.disputed"]},
        {"event_types": []},
    ],
)
def test_attendee_names_shared_false_when_destination_does_not_qualify(
    organization_owner_client: Client, organization: Organization, event: Event, kwargs: dict[str, t.Any]
) -> None:
    _names_destination(organization, **kwargs)
    assert _shared(organization_owner_client, event) is False


@pytest.mark.parametrize("flag", ["WEBHOOKS_ORG_ENABLED", "WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE"])
def test_attendee_names_shared_false_when_gate_is_off(
    organization_owner_client: Client, organization: Organization, event: Event, settings: t.Any, flag: str
) -> None:
    _names_destination(organization)
    setattr(settings, flag, None if flag.endswith("SINCE") else False)
    assert _shared(organization_owner_client, event) is False


def test_attendee_names_shared_ignores_other_organizations(
    organization_owner_client: Client, organization_owner_user: RevelUser, event: Event
) -> None:
    other = Organization.objects.create(name="Other", slug=f"other-{uuid4().hex[:6]}", owner=organization_owner_user)
    _names_destination(other)
    assert _shared(organization_owner_client, event) is False


def test_attendee_names_shared_is_one_query_per_organization_in_a_list(
    organization_owner_client: Client, organization: Organization, event_series: EventSeries
) -> None:
    """A list of events of one organization asks the destination table once, not once per event (gen-13)."""
    _names_destination(organization)
    events = [
        Event.objects.create(
            organization=organization,
            event_series=event_series,
            name=f"Occurrence {i}",
            slug=f"occurrence-{i}",
            start=timezone.now() + datetime.timedelta(days=i + 1),
        )
        for i in range(3)
    ]
    url = reverse("api:generate_series_events", kwargs={"slug": organization.slug, "series_id": event_series.pk})
    counts = []
    for subset in (events[:1], events):
        with (
            patch("events.service.recurrence_service.generate_series_events", return_value=subset),
            CaptureQueriesContext(connection) as ctx,
        ):
            response = organization_owner_client.post(url, content_type=JSON)
        assert response.status_code == 200, response.content
        assert all(e["attendee_names_shared"] is True for e in response.json())
        counts.append(sum('FROM "webhooks_destination"' in q["sql"] for q in ctx.captured_queries))
    assert counts == [1, 1]
