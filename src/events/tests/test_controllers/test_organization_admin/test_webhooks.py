"""Tests for the organization webhook destination endpoints (#1682)."""

import re
import typing as t
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from api.api import api
from common.authentication import I18nJWTAuth, ScopedJWTAuth
from common.safe_http import SafeNetworkError
from common.tests.test_not_impersonated import impersonated_client
from common.throttling import WebhookSecretRotateThrottle, WebhookTestSendThrottle
from events.controllers.organization_admin import OrganizationAdminWebhooksController
from events.models import Organization, OrganizationStaff, PermissionMap, PermissionsSchema
from oauth.tests.test_scope_coverage import APP_TOKEN_CONTROLLERS, ROUTES
from webhooks.models import Delivery, Destination
from webhooks.providers.generic import new_secret
from webhooks.service.delivery import drain_destination
from webhooks.service.destinations import DISABLED_BY_ADMIN
from webhooks.service.test_send import TestResult
from webhooks.tests.helpers import make_delivery, make_destination, response

pytestmark = pytest.mark.django_db

DISCORD_SECRET = "SECRETTOKEN123"
DISCORD_URL = f"https://discord.com/api/webhooks/111/{DISCORD_SECRET}"
DISCORD_URL_2 = "https://discord.com/api/webhooks/222/OTHERSECRET456"
SLACK_URL = "https://hooks.slack.com/services/T0001/B0002/SLACKSECRET789"
APP_TOKEN = "a" * 30
USER_KEY = "b" * 30
ORG_TYPE = "ticket.sold"
JSON = "application/json"


@pytest.fixture(autouse=True)
def _throttling_disabled(settings: t.Any) -> None:
    settings.DISABLE_THROTTLING = True


@pytest.fixture(autouse=True)
def _org_webhooks_enabled(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True


@pytest.fixture
def org_event_type() -> str:
    return ORG_TYPE


def _client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def webhook_staff_client(organization: Organization, django_user_model: t.Type[RevelUser]) -> Client:
    user = django_user_model.objects.create_user(username="wh_staff", email="wh@example.com", password="pass")
    OrganizationStaff.objects.create(
        organization=organization,
        user=user,
        permissions=PermissionsSchema(default=PermissionMap(manage_webhooks=True)).model_dump(mode="json"),
    )
    return _client(user)


@pytest.fixture
def base(organization: Organization) -> str:
    return f"/api/organization-admin/{organization.slug}/webhooks"


@pytest.fixture
def destination(organization: Organization) -> Destination:
    return make_destination(Destination.Scope.ORGANIZATION, organization, event_types=[])


@pytest.fixture
def other_destination(organization_owner_user: RevelUser) -> Destination:
    other = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)
    return make_destination(Destination.Scope.ORGANIZATION, other, event_types=[])


def _routes(dest_id: t.Any) -> list[tuple[str, str, dict[str, t.Any] | None]]:
    """(method, suffix, body) for every route."""
    creds = {"provider": "discord", "url": DISCORD_URL}
    d = f"/destinations/{dest_id}"
    return [
        ("get", "/event-types", None),
        ("get", "/destinations", None),
        ("post", "/destinations", {"name": "n", "credentials": creds}),
        ("get", d, None),
        ("patch", d, {"name": "x"}),
        ("delete", d, None),
        ("post", f"{d}/enable", None),
        ("post", f"{d}/disable", None),
        ("post", f"{d}/test", None),
        ("get", f"{d}/deliveries", None),
        ("get", "/attendee-names-terms", None),
        ("post", f"{d}/rotate-secret", None),
    ]


def _call(client: Client, method: str, url: str, body: dict[str, t.Any] | None = None) -> t.Any:
    kwargs: dict[str, t.Any] = {"content_type": JSON}
    if body is not None:
        kwargs["data"] = body
    return getattr(client, method)(url, **kwargs)


ROUTE_IDS = list(range(12))
WRITE_INDEXES = [2, 4, 5, 6, 7, 8, 11]


# --- access -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("index", ROUTE_IDS)
def test_staff_without_permission_is_refused(
    organization_staff_client: Client, base: str, destination: Destination, index: int
) -> None:
    method, suffix, body = _routes(destination.pk)[index]
    assert _call(organization_staff_client, method, base + suffix, body).status_code == 403


@pytest.mark.parametrize("index", ROUTE_IDS)
def test_plain_member_is_refused(member_client: Client, base: str, destination: Destination, index: int) -> None:
    method, suffix, body = _routes(destination.pk)[index]
    assert _call(member_client, method, base + suffix, body).status_code == 403


@pytest.mark.parametrize("index", ROUTE_IDS)
def test_nonmember_is_refused(nonmember_client: Client, base: str, destination: Destination, index: int) -> None:
    method, suffix, body = _routes(destination.pk)[index]
    # Non-members are rejected by the organization lookup before the permission check runs.
    assert _call(nonmember_client, method, base + suffix, body).status_code == 404


def test_staff_with_permission_can_manage(webhook_staff_client: Client, base: str, destination: Destination) -> None:
    assert webhook_staff_client.get(f"{base}/destinations").status_code == 200
    created = _call(
        webhook_staff_client, "post", f"{base}/destinations", {"name": "n", "credentials": _discord(DISCORD_URL_2)}
    )
    assert created.status_code == 201, created.content


def test_owner_can_manage(organization_owner_client: Client, base: str, destination: Destination) -> None:
    assert organization_owner_client.get(f"{base}/destinations/{destination.pk}").status_code == 200
    assert organization_owner_client.post(f"{base}/destinations/{destination.pk}/disable").status_code == 200


@pytest.mark.parametrize("index", WRITE_INDEXES)
def test_impersonated_session_is_refused_on_writes(
    organization_owner_user: RevelUser, superuser: RevelUser, base: str, destination: Destination, index: int
) -> None:
    method, suffix, body = _routes(destination.pk)[index]
    result = _call(impersonated_client(organization_owner_user, superuser), method, base + suffix, body)
    assert result.status_code == 403, result.content
    assert result.json()["code"] == "impersonated_session"


def test_impersonated_session_can_read(
    organization_owner_user: RevelUser, superuser: RevelUser, base: str, destination: Destination
) -> None:
    client = impersonated_client(organization_owner_user, superuser)
    assert client.get(f"{base}/destinations").status_code == 200
    assert client.get(f"{base}/destinations/{destination.pk}").status_code == 200
    assert client.get(f"{base}/destinations/{destination.pk}/deliveries").status_code == 200
    assert client.get(f"{base}/event-types").status_code == 200


def test_controller_is_session_only() -> None:
    routes = [r for r in ROUTES if r.controller is OrganizationAdminWebhooksController]
    assert len(routes) == 12
    assert all(isinstance(r.auth, I18nJWTAuth) and not isinstance(r.auth, ScopedJWTAuth) for r in routes)
    assert "OrganizationAdminWebhooksController" not in APP_TOKEN_CONTROLLERS


def test_test_send_has_its_own_throttle() -> None:
    assert WebhookTestSendThrottle.scope == "webhook_test_send"
    assert WebhookTestSendThrottle.rate == "10/hour"
    test_routes = [
        r for r in ROUTES if r.controller is OrganizationAdminWebhooksController and r.label.endswith("/test")
    ]
    assert len(test_routes) == 1
    operations = [
        operation
        for _prefix, router in api._routers  # noqa: SLF001
        if getattr(router, "controller_class", None) is OrganizationAdminWebhooksController
        for path, path_view in router.path_operations.items()
        for operation in path_view.operations
        if path.endswith("/test")
    ]
    assert len(operations) == 1
    assert any(isinstance(throttle, WebhookTestSendThrottle) for throttle in operations[0].throttle_objects)


@pytest.mark.parametrize("index", [3, 4, 5, 6, 7, 8, 9, 11])
def test_other_organizations_destination_is_404(
    organization_owner_client: Client, base: str, other_destination: Destination, index: int
) -> None:
    method, suffix, body = _routes(other_destination.pk)[index]
    assert _call(organization_owner_client, method, base + suffix, body).status_code == 404
    assert Destination.objects.filter(pk=other_destination.pk).exists()


# --- create -------------------------------------------------------------------------------------------------


def _discord(url: str = DISCORD_URL) -> dict[str, t.Any]:
    return {"provider": "discord", "url": url}


def test_create_returns_no_secret(organization_owner_client: Client, base: str, organization: Organization) -> None:
    result = _call(
        organization_owner_client, "post", f"{base}/destinations", {"name": "Alerts", "credentials": _discord()}
    )
    assert result.status_code == 201, result.content
    body = result.json()
    assert body["target_hint"]
    assert body["provider"] == "discord"
    assert "credentials" not in body
    assert DISCORD_SECRET not in result.content.decode()
    assert "discord.com/api" not in result.content.decode()
    stored = organization.webhook_destinations.get()
    assert stored.get_credentials()["url"] == DISCORD_URL
    listed = organization_owner_client.get(f"{base}/destinations")
    assert DISCORD_SECRET not in listed.content.decode()


def test_create_invalid_credentials(organization_owner_client: Client, base: str) -> None:
    result = _call(
        organization_owner_client,
        "post",
        f"{base}/destinations",
        {"name": "n", "credentials": _discord("https://evil.example/hook")},
    )
    assert result.status_code == 400
    assert result.json()["code"] == "invalid_credentials"
    assert "evil.example" not in result.content.decode()


def test_create_unknown_provider_is_422(organization_owner_client: Client, base: str) -> None:
    result = _call(
        organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": {"provider": "x"}}
    )
    assert result.status_code == 422


def test_create_limit(
    organization_owner_client: Client, base: str, organization: Organization, settings: t.Any
) -> None:
    for _ in range(settings.WEBHOOKS_MAX_DESTINATIONS_PER_ORG):
        make_destination(Destination.Scope.ORGANIZATION, organization)
    result = _call(organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": _discord()})
    assert result.status_code == 400
    assert result.json()["code"] == "destination_limit_reached"


def test_create_unknown_event_type(organization_owner_client: Client, base: str) -> None:
    body = {"name": "n", "event_types": ["nope"], "credentials": _discord()}
    result = _call(organization_owner_client, "post", f"{base}/destinations", body)
    assert result.status_code == 400
    assert result.json()["code"] == "invalid_event_types"


def test_create_with_valid_event_type_and_listing(
    organization_owner_client: Client, base: str, org_event_type: str
) -> None:
    body = {"name": "n", "event_types": [org_event_type], "credentials": _discord()}
    result = _call(organization_owner_client, "post", f"{base}/destinations", body)
    assert result.status_code == 201
    assert result.json()["event_types"] == [org_event_type]
    assert org_event_type in organization_owner_client.get(f"{base}/event-types").json()


def test_event_types_is_sorted_list(organization_owner_client: Client, base: str, org_event_type: str) -> None:
    result = organization_owner_client.get(f"{base}/event-types").json()
    assert result == sorted(result)


def test_pushover_create_checks_online(organization_owner_client: Client, base: str) -> None:
    body = {
        "name": "p",
        "credentials": {"provider": "pushover", "app_token": APP_TOKEN, "user_key": USER_KEY},
    }
    ok = response(200, {"status": 1})
    with patch("webhooks.providers.pushover.safe_request", return_value=ok) as request:
        result = _call(organization_owner_client, "post", f"{base}/destinations", body)
    assert result.status_code == 201, result.content
    request.assert_called_once()
    assert APP_TOKEN not in result.content.decode()
    assert USER_KEY not in result.content.decode()


def test_pushover_unreachable_is_503(organization_owner_client: Client, base: str) -> None:
    body = {"name": "p", "credentials": {"provider": "pushover", "app_token": APP_TOKEN, "user_key": USER_KEY}}
    with patch("webhooks.providers.pushover.safe_request", side_effect=SafeNetworkError("down")):
        result = _call(organization_owner_client, "post", f"{base}/destinations", body)
    assert result.status_code == 503
    assert result.json()["code"] == "credentials_check_unavailable"


def test_list_is_ordered_and_scoped(
    organization_owner_client: Client, base: str, organization: Organization, other_destination: Destination
) -> None:
    first = make_destination(Destination.Scope.ORGANIZATION, organization, name="first")
    second = make_destination(Destination.Scope.ORGANIZATION, organization, name="second")
    make_destination()  # operator destination
    result = organization_owner_client.get(f"{base}/destinations").json()
    assert [item["id"] for item in result] == [str(first.pk), str(second.pk)]


# --- patch --------------------------------------------------------------------------------------------------


def test_patch_name_only(organization_owner_client: Client, base: str, destination: Destination) -> None:
    hint = destination.target_hint
    result = _call(organization_owner_client, "patch", f"{base}/destinations/{destination.pk}", {"name": "New"})
    assert result.status_code == 200
    assert result.json()["name"] == "New"
    destination.refresh_from_db()
    assert destination.target_hint == hint
    assert destination.get_credentials()["url"]


def test_patch_credentials_updates_hint(
    organization_owner_client: Client, base: str, organization: Organization
) -> None:
    created = _call(
        organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": _discord()}
    ).json()
    result = _call(
        organization_owner_client,
        "patch",
        f"{base}/destinations/{created['id']}",
        {"credentials": _discord(DISCORD_URL_2)},
    )
    assert result.status_code == 200, result.content
    assert result.json()["target_hint"] != created["target_hint"]
    assert "OTHERSECRET456" not in result.content.decode()
    stored = Destination.objects.get(pk=created["id"])
    assert stored.get_credentials()["url"] == DISCORD_URL_2


@pytest.mark.parametrize(
    "credentials",
    [
        {"provider": "discord", "url": "https://evil.example/api/webhooks/1/x"},
        {"provider": "slack", "url": "https://evil.example/services/T1/B2/x"},
    ],
)
def test_patch_off_host_credentials_rejected(
    organization_owner_client: Client, base: str, organization: Organization, credentials: dict[str, t.Any]
) -> None:
    provider = credentials["provider"]
    good = _discord() if provider == "discord" else {"provider": "slack", "url": SLACK_URL}
    created = _call(organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": good})
    assert created.status_code == 201, created.content
    result = _call(
        organization_owner_client, "patch", f"{base}/destinations/{created.json()['id']}", {"credentials": credentials}
    )
    assert result.status_code == 400
    assert result.json()["code"] == "invalid_credentials"
    assert "evil.example" not in result.content.decode()
    stored = Destination.objects.get(pk=created.json()["id"])
    assert stored.target_hint == created.json()["target_hint"]
    assert stored.get_credentials()["url"] == good["url"]


def test_patch_partial_credentials_keep_stored_value(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    before = destination.get_credentials()["url"]
    result = _call(
        organization_owner_client,
        "patch",
        f"{base}/destinations/{destination.pk}",
        {"credentials": {"provider": "discord", "thread_id": "12345"}},
    )
    assert result.status_code == 200, result.content
    creds = Destination.objects.get(pk=destination.pk).get_credentials()
    assert creds["url"] == before
    assert creds["thread_id"] == "12345"


def test_patch_empty_thread_id_clears_it(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    """#1726: "" removes the stored thread id; null keeps it."""
    url = f"{base}/destinations/{destination.pk}"
    _call(organization_owner_client, "patch", url, {"credentials": {"provider": "discord", "thread_id": "12345"}})
    kept = _call(organization_owner_client, "patch", url, {"credentials": {"provider": "discord", "thread_id": None}})
    assert kept.status_code == 200, kept.content
    assert Destination.objects.get(pk=destination.pk).get_credentials()["thread_id"] == "12345"

    cleared = _call(organization_owner_client, "patch", url, {"credentials": {"provider": "discord", "thread_id": ""}})
    assert cleared.status_code == 200, cleared.content
    creds = Destination.objects.get(pk=destination.pk).get_credentials()
    assert creds.get("thread_id") is None  # Removed, not stored as "".
    assert creds["url"]


def test_patch_empty_timezone_resets_to_default(
    organization_owner_client: Client, base: str, destination: Destination, settings: t.Any
) -> None:
    """#1726: "" resets the timezone to the default; null and absent keep it."""
    url = f"{base}/destinations/{destination.pk}"
    other = "America/New_York" if settings.TIME_ZONE != "America/New_York" else "Asia/Tokyo"
    assert _call(organization_owner_client, "patch", url, {"timezone": other}).status_code == 200
    assert _call(organization_owner_client, "patch", url, {"timezone": None}).status_code == 200
    assert _call(organization_owner_client, "patch", url, {"name": "x"}).status_code == 200
    destination.refresh_from_db()
    assert destination.timezone == other

    result = _call(organization_owner_client, "patch", url, {"timezone": ""})
    assert result.status_code == 200, result.content
    destination.refresh_from_db()
    assert destination.timezone == settings.TIME_ZONE  # The test organization has no city.


def test_patch_unknown_timezone_rejected(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    result = _call(organization_owner_client, "patch", f"{base}/destinations/{destination.pk}", {"timezone": "Mars/X"})
    assert result.status_code in (400, 422)


def test_patch_provider_mismatch(organization_owner_client: Client, base: str, destination: Destination) -> None:
    body = {"credentials": {"provider": "pushover", "app_token": APP_TOKEN, "user_key": USER_KEY}}
    result = _call(organization_owner_client, "patch", f"{base}/destinations/{destination.pk}", body)
    assert result.status_code == 400
    assert result.json()["code"] == "provider_mismatch"


def test_patch_unknown_event_type(organization_owner_client: Client, base: str, destination: Destination) -> None:
    result = _call(
        organization_owner_client, "patch", f"{base}/destinations/{destination.pk}", {"event_types": ["nope"]}
    )
    assert result.status_code == 400
    assert result.json()["code"] == "invalid_event_types"


def test_history_never_holds_the_secret(
    organization_owner_client: Client, base: str, organization: Organization
) -> None:
    created = _call(
        organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": _discord()}
    ).json()
    _call(
        organization_owner_client,
        "patch",
        f"{base}/destinations/{created['id']}",
        {"credentials": _discord(DISCORD_URL_2), "name": "m"},
    )
    rows = Destination.history.filter(id=created["id"])
    assert rows.count() >= 2
    dump = " ".join(str(row.__dict__) for row in rows)
    assert DISCORD_SECRET not in dump
    assert "OTHERSECRET456" not in dump


# --- delete, enable, disable --------------------------------------------------------------------------------


def test_delete(organization_owner_client: Client, base: str, destination: Destination) -> None:
    result = organization_owner_client.delete(f"{base}/destinations/{destination.pk}")
    assert result.status_code == 204
    assert not Destination.objects.filter(pk=destination.pk).exists()


def test_enable_resets_failures(organization_owner_client: Client, base: str, destination: Destination) -> None:
    Destination.objects.filter(pk=destination.pk).update(
        enabled=False,
        disabled_reason="x",
        consecutive_failures=5,
        first_failure_at=timezone.now(),
        paused_until=timezone.now(),
    )
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/enable")
    assert result.status_code == 200
    assert result.json()["enabled"] is True
    destination.refresh_from_db()
    assert destination.consecutive_failures == 0
    assert destination.first_failure_at is None
    assert destination.paused_until is None
    assert destination.disabled_reason == ""


def test_enable_after_a_transfer_is_for_the_owner_only(
    organization_owner_client: Client,
    webhook_staff_client: Client,
    base: str,
    organization: Organization,
    destination: Destination,
) -> None:
    """#1725: staff with manage_webhooks get 403 owner_review_required; the owner can enable."""
    from webhooks.service.org_destinations import disable_for_ownership_transfer

    disable_for_ownership_transfer(organization)
    url = f"{base}/destinations/{destination.pk}/enable"

    refused = webhook_staff_client.post(url)
    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "owner_review_required"
    assert Destination.objects.get(pk=destination.pk).enabled is False

    # Disabling first must not swap the reason and so lift the owner-review lock.
    disabled = webhook_staff_client.post(f"{base}/destinations/{destination.pk}/disable")
    assert disabled.status_code == 200, disabled.content
    again = webhook_staff_client.post(url)
    assert again.status_code == 403, again.content
    assert again.json()["code"] == "owner_review_required"

    assert Destination.objects.get(pk=destination.pk).disabled_reason == "disabled after an ownership transfer"

    with patch("webhooks.service.org_destinations.send_test") as send:
        tested = webhook_staff_client.post(f"{base}/destinations/{destination.pk}/test")
    assert tested.status_code == 403, tested.content
    assert tested.json()["code"] == "owner_review_required"
    send.assert_not_called()

    # Under review, staff change nothing: not the target, not the data it gets.
    detail = f"{base}/destinations/{destination.pk}"
    stored = Destination.objects.get(pk=destination.pk)
    for body in (
        {"credentials": _discord(DISCORD_URL_2)},
        {"event_types": [ORG_TYPE]},
        {"name": "Renamed"},
    ):
        refused_patch = _call(webhook_staff_client, "patch", detail, body)
        assert refused_patch.status_code == 403, refused_patch.content
        assert refused_patch.json()["code"] == "owner_review_required"
    after = Destination.objects.get(pk=destination.pk)
    assert (after.name, after.event_types, after.get_credentials()["url"]) == (
        stored.name,
        stored.event_types,
        stored.get_credentials()["url"],
    )
    assert _call(organization_owner_client, "patch", detail, {"name": "Reviewed"}).status_code == 200

    with patch("webhooks.service.org_destinations.send_test", return_value=TestResult(ok=True, status=200)) as send:
        assert organization_owner_client.post(f"{base}/destinations/{destination.pk}/test").status_code == 200
    send.assert_called_once()

    allowed = organization_owner_client.post(url)
    assert allowed.status_code == 200, allowed.content
    assert Destination.objects.get(pk=destination.pk).enabled is True


def test_staff_can_delete_a_destination_under_owner_review(
    webhook_staff_client: Client, base: str, organization: Organization, destination: Destination
) -> None:
    """A delete sends nothing anywhere, so it stays open to staff during the owner's review (#1725)."""
    from webhooks.service.org_destinations import disable_for_ownership_transfer

    disable_for_ownership_transfer(organization)
    assert webhook_staff_client.delete(f"{base}/destinations/{destination.pk}").status_code == 204
    assert not Destination.objects.filter(pk=destination.pk).exists()


@pytest.mark.parametrize("client_fixture", ["organization_owner_client", "webhook_staff_client"])
def test_enable_refused_when_an_admin_disabled_it(
    request: pytest.FixtureRequest, client_fixture: str, base: str, destination: Destination
) -> None:
    client: Client = request.getfixturevalue(client_fixture)
    Destination.objects.filter(pk=destination.pk).update(enabled=False, disabled_reason=DISABLED_BY_ADMIN)
    result = client.post(f"{base}/destinations/{destination.pk}/enable")
    assert result.status_code == 400
    assert result.json()["code"] == "disabled_by_operator"
    destination.refresh_from_db()
    assert destination.enabled is False
    assert destination.disabled_reason == DISABLED_BY_ADMIN


def test_enable_works_after_an_automatic_disable(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    Destination.objects.filter(pk=destination.pk).update(enabled=False, disabled_reason="gone: http_410")
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/enable")
    assert result.status_code == 200
    destination.refresh_from_db()
    assert destination.enabled is True


def test_disable_keeps_the_admin_lock(organization_owner_client: Client, base: str, destination: Destination) -> None:
    Destination.objects.filter(pk=destination.pk).update(enabled=False, disabled_reason=DISABLED_BY_ADMIN)
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/disable")
    assert result.status_code == 200
    destination.refresh_from_db()
    assert destination.enabled is False
    assert destination.disabled_reason == DISABLED_BY_ADMIN
    again = organization_owner_client.post(f"{base}/destinations/{destination.pk}/enable")
    assert again.status_code == 400


def test_disable_skips_pending_deliveries(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    pending = make_delivery(destination)
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/disable")
    assert result.status_code == 200
    assert result.json()["enabled"] is False
    assert result.json()["disabled_reason"] == "disabled by the organization"
    pending.refresh_from_db()
    assert pending.status == Delivery.Status.SKIPPED


# --- test send ----------------------------------------------------------------------------------------------


def test_send_test_ok(organization_owner_client: Client, base: str, destination: Destination) -> None:
    with patch("webhooks.service.test_send.safe_request", return_value=response(204)) as request:
        result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/test")
    assert result.status_code == 200
    assert result.json() == {"ok": True, "error_class": "", "status": 204}
    assert request.call_args.kwargs["total_timeout"] == 5.0
    assert not Delivery.objects.exists()


def test_send_test_http_failure(organization_owner_client: Client, base: str, destination: Destination) -> None:
    with patch("webhooks.service.test_send.safe_request", return_value=response(500, b"remote secret text")):
        result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/test")
    assert result.json() == {"ok": False, "error_class": "http_500", "status": 500}
    assert "remote secret text" not in result.content.decode()
    destination.refresh_from_db()
    assert destination.consecutive_failures == 0


def test_send_test_network_failure(organization_owner_client: Client, base: str, destination: Destination) -> None:
    with patch("webhooks.service.test_send.safe_request", side_effect=SafeNetworkError("boom https://x")):
        result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/test")
    assert result.json() == {"ok": False, "error_class": "SafeNetworkError", "status": None}
    destination.refresh_from_db()
    assert destination.consecutive_failures == 0


def test_patch_refused_when_an_admin_disabled_it(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    Destination.objects.filter(pk=destination.pk).update(enabled=False, disabled_reason=DISABLED_BY_ADMIN)
    result = organization_owner_client.patch(
        f"{base}/destinations/{destination.pk}", {"name": "renamed"}, content_type="application/json"
    )
    assert result.status_code == 400
    assert result.json()["code"] == "disabled_by_operator"
    destination.refresh_from_db()
    assert destination.name != "renamed"


def test_send_test_refused_when_an_admin_disabled_it(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    Destination.objects.filter(pk=destination.pk).update(enabled=False, disabled_reason=DISABLED_BY_ADMIN)
    with patch("webhooks.service.test_send.safe_request", return_value=response(204)) as request:
        result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/test")
    assert result.status_code == 400
    assert result.json()["code"] == "disabled_by_operator"
    request.assert_not_called()


# --- deliveries ---------------------------------------------------------------------------------------------


def test_deliveries_list_and_filter(organization_owner_client: Client, base: str, destination: Destination) -> None:
    ok = make_delivery(destination, "ok", status=Delivery.Status.SUCCEEDED, attempts=1, last_status=204, duration_ms=12)
    bad = make_delivery(
        destination, "bad", status=Delivery.Status.FAILED, attempts=3, last_status=500, error_class="http_500"
    )
    url = f"{base}/destinations/{destination.pk}/deliveries"
    result = organization_owner_client.get(url).json()
    assert result["count"] == 2
    assert [item["id"] for item in result["results"]] == [str(bad.pk), str(ok.pk)]
    by_id = {item["id"]: item for item in result["results"]}
    assert by_id[str(bad.pk)]["status"] == "failed"
    assert by_id[str(bad.pk)]["error_class"] == "http_500"
    assert by_id[str(bad.pk)]["event_type"] == "test.ping"
    filtered = organization_owner_client.get(url, {"status": "succeeded"}).json()
    assert [item["id"] for item in filtered["results"]] == [str(ok.pk)]


DELIVERY_KEYS = {
    "id",
    "event_type",
    "status",
    "attempts",
    "last_status",
    "error_class",
    "duration_ms",
    "created_at",
    "next_attempt_at",
}


def test_delivery_log_never_leaks_remote_text(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    """Rows are produced by the real engine; remote bodies and error texts must not reach the log."""
    outcomes: list[dict[str, t.Any]] = [
        {"return_value": response(500, b"REMOTEBODYSENTINEL")},
        {"side_effect": SafeNetworkError("REMOTEERRSENTINEL")},
        {"return_value": response(200, b"OKBODYSENTINEL")},
    ]
    for i, outcome in enumerate(outcomes):
        make_delivery(destination, f"m{i}")
        with patch("webhooks.service.delivery.safe_request", **outcome):
            drain_destination(destination.pk)
    assert Delivery.objects.filter(status=Delivery.Status.SUCCEEDED).count() == 1
    assert Delivery.objects.exclude(error_class="").count() == 2

    result = organization_owner_client.get(f"{base}/destinations/{destination.pk}/deliveries")
    assert result.status_code == 200
    body = result.content.decode()
    for sentinel in ("REMOTEBODYSENTINEL", "REMOTEERRSENTINEL", "OKBODYSENTINEL"):
        assert sentinel not in body
    items = result.json()["results"]
    assert len(items) == 3
    for item in items:
        assert set(item) == DELIVERY_KEYS
        assert item["error_class"] is None or re.fullmatch(r"|http_\d{3}|[A-Za-z]+|lease_expired", item["error_class"])
    assert {item["error_class"] for item in items} == {"", "http_500", "SafeNetworkError"}


def test_deliveries_query_count_is_flat(
    organization_owner_client: Client, base: str, destination: Destination, django_assert_max_num_queries: t.Any
) -> None:
    for i in range(5):
        make_delivery(destination, f"m{i}")
    with django_assert_max_num_queries(12):
        assert organization_owner_client.get(f"{base}/destinations/{destination.pk}/deliveries").status_code == 200


# --- generic provider: secret, rotation, flag ---------------------------------------------------------------

GENERIC_URL = "https://hooks.example.com/x?token=abc"
GENERIC_URL_2 = "https://hooks.example.com/y?token=def"


def _generic(url: str = GENERIC_URL, **extra: t.Any) -> dict[str, t.Any]:
    return {"provider": "generic", "url": url, **extra}


@pytest.fixture(autouse=True)
def _resolve_ok() -> t.Iterator[t.Any]:
    """Do not touch DNS: the save-time target check is a mock."""
    with patch("webhooks.service.destinations.resolve_target") as mock:
        yield mock


@pytest.fixture
def generic_on(settings: t.Any) -> None:
    settings.WEBHOOKS_GENERIC_ENABLED = True


@pytest.fixture
def generic_destination(generic_on: None, organization_owner_client: Client, base: str) -> tuple[Destination, str]:
    result = _call(organization_owner_client, "post", f"{base}/destinations", {"name": "g", "credentials": _generic()})
    assert result.status_code == 201, result.content
    return Destination.objects.get(pk=result.json()["id"]), result.json()["secret"]


@pytest.mark.usefixtures("generic_on")
def test_create_generic_returns_the_secret_once(organization_owner_client: Client, base: str) -> None:
    supplied = new_secret()
    result = _call(
        organization_owner_client,
        "post",
        f"{base}/destinations",
        {"name": "g", "credentials": _generic(secret=supplied)},
    )
    assert result.status_code == 201, result.content
    assert result["Cache-Control"] == "no-store"
    secret = result.json()["secret"]
    stored = Destination.objects.get(pk=result.json()["id"]).get_credentials()
    assert secret.startswith("whsec_")
    assert secret == stored["secret"]
    assert secret != supplied  # a caller-supplied secret is ignored
    assert "credentials" not in result.json()


def test_create_non_generic_has_no_secret(organization_owner_client: Client, base: str) -> None:
    result = _call(organization_owner_client, "post", f"{base}/destinations", {"name": "n", "credentials": _discord()})
    assert result.status_code == 201, result.content
    assert result.json()["secret"] is None


def test_generic_secret_is_never_in_later_responses(
    organization_owner_client: Client, base: str, generic_destination: tuple[Destination, str]
) -> None:
    destination, secret = generic_destination
    url = f"{base}/destinations/{destination.pk}"
    patched = _call(
        organization_owner_client, "patch", url, {"credentials": {"provider": "generic", "url": GENERIC_URL_2}}
    )
    assert patched.status_code == 200, patched.content
    for result in (
        organization_owner_client.get(url),
        organization_owner_client.get(f"{base}/destinations"),
        patched,
    ):
        assert result.status_code == 200
        assert secret not in result.content.decode()
        assert "secret" not in str(result.json())
    assert Destination.objects.get(pk=destination.pk).get_credentials()["secret"] == secret


def test_rotate_secret(
    organization_owner_client: Client, base: str, generic_destination: tuple[Destination, str]
) -> None:
    destination, old = generic_destination
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/rotate-secret")
    assert result.status_code == 200, result.content
    assert result["Cache-Control"] == "no-store"
    new = result.json()["secret"]
    assert new.startswith("whsec_")
    assert new != old
    stored = Destination.objects.get(pk=destination.pk).get_credentials()
    assert stored["secret"] == new
    assert stored["previous_secret"] == old
    for later in (
        organization_owner_client.get(f"{base}/destinations/{destination.pk}"),
        organization_owner_client.get(f"{base}/destinations"),
    ):
        body = later.content.decode()
        assert old not in body
        assert new not in body


def test_rotate_secret_of_non_generic_is_400(
    organization_owner_client: Client, base: str, destination: Destination
) -> None:
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/rotate-secret")
    assert result.status_code == 400
    assert result.json()["code"] == "provider_mismatch"


def test_generic_is_hidden_while_the_flag_is_off(
    organization_owner_client: Client,
    base: str,
    generic_destination: tuple[Destination, str],
    destination: Destination,
    settings: t.Any,
) -> None:
    generic, _secret = generic_destination
    settings.WEBHOOKS_GENERIC_ENABLED = False
    assert organization_owner_client.get(f"{base}/destinations/{generic.pk}").status_code == 404
    assert organization_owner_client.post(f"{base}/destinations/{generic.pk}/rotate-secret").status_code == 404
    listed = organization_owner_client.get(f"{base}/destinations").json()
    assert [item["id"] for item in listed] == [str(destination.pk)]
    created = _call(
        organization_owner_client, "post", f"{base}/destinations", {"name": "g2", "credentials": _generic()}
    )
    assert created.status_code == 404
    assert organization_owner_client.post(f"{base}/destinations/{destination.pk}/disable").status_code == 200


def test_rotate_secret_has_its_own_throttle() -> None:
    assert WebhookSecretRotateThrottle.scope == "webhook_secret_rotate"
    operations = [
        operation
        for _prefix, router in api._routers  # noqa: SLF001
        if getattr(router, "controller_class", None) is OrganizationAdminWebhooksController
        for path, path_view in router.path_operations.items()
        for operation in path_view.operations
        if path.endswith("/rotate-secret")
    ]
    assert len(operations) == 1
    assert any(isinstance(throttle, WebhookSecretRotateThrottle) for throttle in operations[0].throttle_objects)


def test_rotate_secret_refused_without_permission_or_when_impersonated(
    organization_staff_client: Client,
    organization_owner_user: RevelUser,
    superuser: RevelUser,
    base: str,
    generic_destination: tuple[Destination, str],
) -> None:
    destination, secret = generic_destination
    url = f"{base}/destinations/{destination.pk}/rotate-secret"
    assert organization_staff_client.post(url).status_code == 403
    result = impersonated_client(organization_owner_user, superuser).post(url)
    assert result.status_code == 403
    assert result.json()["code"] == "impersonated_session"
    assert Destination.objects.get(pk=destination.pk).get_credentials()["secret"] == secret


def test_rotate_secret_of_another_organizations_generic_destination_is_404(
    generic_on: None, organization_owner_client: Client, base: str, organization_owner_user: RevelUser
) -> None:
    other = Organization.objects.create(name="Other", slug="other", owner=organization_owner_user)
    destination = make_destination(Destination.Scope.ORGANIZATION, other, event_types=[])
    secret = new_secret()
    destination.provider = Destination.Provider.GENERIC
    destination.set_credentials({"url": GENERIC_URL, "secret": secret})
    destination.save()
    result = organization_owner_client.post(f"{base}/destinations/{destination.pk}/rotate-secret")
    assert result.status_code == 404
    assert Destination.objects.get(pk=destination.pk).get_credentials()["secret"] == secret


def test_patch_under_owner_review_answers_404_when_the_organization_is_deleted_meanwhile(
    organization_owner_client: Client,
    base: str,
    organization: Organization,
    destination: Destination,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1701: the organization (and its destinations) are deleted after the route loaded the destination."""
    from webhooks.service import org_destinations

    org_destinations.disable_for_ownership_transfer(organization)
    real_update = org_destinations.update_destination

    def delete_then_update(*args: t.Any, **kwargs: t.Any) -> None:
        Organization.objects.filter(pk=organization.pk).delete()
        real_update(*args, **kwargs)

    monkeypatch.setattr(org_destinations, "update_destination", delete_then_update)

    result = _call(organization_owner_client, "patch", f"{base}/destinations/{destination.pk}", {"name": "Late"})

    assert result.status_code == 404, result.content
