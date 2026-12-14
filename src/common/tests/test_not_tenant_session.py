"""The ``NotTenantSession`` guard: tenant-bound access tokens are refused on credential-minting routes (#1891)."""

import json
import time
import typing as t
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from common.permissions import NotTenantSession
from events.models import Event, MembershipTier, Organization, OrganizationDomain
from events.service import custom_domain_service

pytestmark = pytest.mark.django_db

HOST = "events.example.com"
GUARD_MESSAGE = "This action requires signing in on the main site."
GUARD_BODY = {"detail": GUARD_MESSAGE, "code": "tenant_session"}


@pytest.fixture
def domain(organization: Organization) -> OrganizationDomain:
    """An ACTIVE custom domain, so a token bound to ``HOST`` passes the session validator."""
    organization.custom_domain_enabled = True
    organization.save(update_fields=["custom_domain_enabled"])
    row = OrganizationDomain.objects.create(organization=organization, hostname=HOST, cloudflare_hostname_id="cf-1")
    custom_domain_service.activate_domain(row)
    OrganizationDomain.objects.filter(pk=row.pk).update(verified_at=timezone.now() - timedelta(hours=1))
    cache.clear()
    return row


def tenant_client(user: RevelUser) -> Client:
    """A client carrying an access token bound to ``HOST``."""
    refresh = RefreshToken.for_user(user)
    refresh.payload.update({"tenant_host": HOST, "tenant_session_iat": int(time.time())})
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


def platform_client(user: RevelUser) -> Client:
    """A client carrying a normal (platform) access token."""
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def test_guard_lets_non_jwt_requests_through() -> None:
    """No JWT claims means no JWT session (e.g. an OAuth app token), so it cannot be a tenant session."""
    request = RequestFactory().get("/")
    assert NotTenantSession().has_permission(request, t.cast(t.Any, None)) is True


def test_guard_allows_platform_claims_and_refuses_tenant_ones() -> None:
    request = RequestFactory().get("/")
    request.jwt_claims = {"user_id": "x"}  # type: ignore[attr-defined]
    assert NotTenantSession().has_permission(request, t.cast(t.Any, None)) is True
    request.jwt_claims = {"tenant_host": HOST, "tenant_session_iat": 1}  # type: ignore[attr-defined]
    assert NotTenantSession().has_permission(request, t.cast(t.Any, None)) is False


def test_guard_message() -> None:
    assert NotTenantSession().message == GUARD_BODY


def test_claim_name_matches_accounts_constant() -> None:
    from accounts.service.tenant_session import TENANT_HOST_CLAIM

    assert TENANT_HOST_CLAIM == "tenant_host"


def _create_org_token(client: Client, organization: Organization) -> t.Any:
    tier = MembershipTier.objects.get(organization=organization, name="General membership")
    payload = {"name": "T", "duration": 60, "max_uses": 1, "membership_tier_id": str(tier.id)}
    return client.post(
        f"/api/organization-admin/{organization.slug}/tokens", data=json.dumps(payload), content_type="application/json"
    )


def _update_org_token(client: Client, organization: Organization) -> t.Any:
    return client.put(
        f"/api/organization-admin/{organization.slug}/tokens/nope",
        data=json.dumps({"name": "x"}),
        content_type="application/json",
    )


def _create_webhook(client: Client, organization: Organization) -> t.Any:
    return client.post(
        f"/api/organization-admin/{organization.slug}/webhooks/destinations",
        data=json.dumps({"name": "d", "credentials": {"provider": "generic", "url": "https://hook.example/x"}}),
        content_type="application/json",
    )


def _update_webhook(client: Client, organization: Organization) -> t.Any:
    return client.patch(
        f"/api/organization-admin/{organization.slug}/webhooks/destinations/00000000-0000-4000-8000-000000000000",
        data=json.dumps({"name": "x"}),
        content_type="application/json",
    )


def _rotate_webhook(client: Client, organization: Organization) -> t.Any:
    return client.post(
        f"/api/organization-admin/{organization.slug}/webhooks/destinations/00000000-0000-4000-8000-000000000000/rotate-secret"
    )


def _telegram_connect(client: Client, organization: Organization) -> t.Any:
    return client.post("/api/telegram/connect", data=json.dumps({"otp": "123456789"}), content_type="application/json")


def _event(organization: Organization) -> Event:
    return Event.objects.create(
        organization=organization, name="E", slug="e", start=timezone.now() + timedelta(days=7), status="open"
    )


def _create_event_token(client: Client, organization: Organization) -> t.Any:
    return client.post(
        f"/api/event-admin/{_event(organization).id}/tokens", data=json.dumps({}), content_type="application/json"
    )


def _update_event_token(client: Client, organization: Organization) -> t.Any:
    return client.put(
        f"/api/event-admin/{_event(organization).id}/tokens/nope",
        data=json.dumps({}),
        content_type="application/json",
    )


def _json(client: Client, method: str, url: str, body: dict[str, t.Any] | None = None) -> t.Any:
    return getattr(client, method)(url, data=json.dumps(body or {}), content_type="application/json")


UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


def _add_staff(client: Client, organization: Organization) -> t.Any:
    return _json(client, "post", f"/api/organization-admin/{organization.slug}/staff/{UNKNOWN_ID}")


def _update_staff_permissions(client: Client, organization: Organization) -> t.Any:
    return _json(client, "put", f"/api/organization-admin/{organization.slug}/staff/{UNKNOWN_ID}/permissions", {})


def _create_member_invitation(client: Client, organization: Organization) -> t.Any:
    return _json(
        client,
        "post",
        f"/api/organization-admin/{organization.slug}/member-invitations",
        {"user_id": UNKNOWN_ID, "tier_id": UNKNOWN_ID},
    )


def _org_stripe_connect(client: Client, organization: Organization) -> t.Any:
    # An unknown event id makes the platform-side route answer 404 before any Stripe call.
    return _json(
        client,
        "post",
        f"/api/organization-admin/{organization.slug}/stripe/connect",
        {"email": "owner@example.com", "return_to": "event", "event_id": UNKNOWN_ID},
    )


def _referral_stripe_connect(client: Client, organization: Organization) -> t.Any:
    # The owner has no referral code, so the platform-side route answers 403 before any Stripe call.
    return client.post("/api/referral/stripe/connect")


def _integration_connect(client: Client, organization: Organization) -> t.Any:
    return client.post(f"/api/organization-admin/{organization.slug}/integrations/nope/connect")


def _integration_select_account(client: Client, organization: Organization) -> t.Any:
    return _json(
        client,
        "post",
        f"/api/organization-admin/{organization.slug}/integrations/nope/select-account",
        {"remote_id": "x"},
    )


def _list_org_tokens(client: Client, organization: Organization) -> t.Any:
    return client.get(f"/api/organization-admin/{organization.slug}/tokens")


def _list_event_tokens(client: Client, organization: Organization) -> t.Any:
    return client.get(f"/api/event-admin/{_event(organization).id}/tokens")


CALLS = [
    pytest.param(_create_org_token, id="create_org_token"),
    pytest.param(_update_org_token, id="update_org_token"),
    pytest.param(_create_webhook, id="create_webhook"),
    pytest.param(_update_webhook, id="update_webhook"),
    pytest.param(_rotate_webhook, id="rotate_webhook_secret"),
    pytest.param(_telegram_connect, id="telegram_connect"),
    pytest.param(_create_event_token, id="create_event_token"),
    pytest.param(_update_event_token, id="update_event_token"),
    pytest.param(_add_staff, id="add_staff"),
    pytest.param(_update_staff_permissions, id="update_staff_permissions"),
    pytest.param(_create_member_invitation, id="create_member_invitation"),
    pytest.param(_org_stripe_connect, id="org_stripe_connect"),
    pytest.param(_referral_stripe_connect, id="referral_stripe_connect"),
    pytest.param(_integration_connect, id="integration_connect"),
    pytest.param(_integration_select_account, id="integration_select_account"),
    pytest.param(_list_org_tokens, id="list_org_tokens"),
    pytest.param(_list_event_tokens, id="list_event_tokens"),
]


@pytest.fixture(autouse=True)
def _flags(settings: t.Any) -> None:
    settings.FEATURE_TELEGRAM = True
    settings.WEBHOOKS_ORG_ENABLED = True
    settings.DISABLE_THROTTLING = True


@pytest.mark.parametrize("call", CALLS)
def test_tenant_token_is_refused(
    call: t.Callable[[Client, Organization], t.Any], organization: Organization, domain: OrganizationDomain
) -> None:
    response = call(tenant_client(organization.owner), organization)
    assert response.status_code == 403, response.content
    assert response.json() == GUARD_BODY


@pytest.mark.parametrize("call", CALLS)
def test_platform_token_is_not_refused_by_the_guard(
    call: t.Callable[[Client, Organization], t.Any], organization: Organization
) -> None:
    response = call(platform_client(organization.owner), organization)
    # The route runs its own checks (404 for a made-up id, 400 for a bad OTP), but the session is accepted.
    assert response.status_code != 401, response.content
    assert response.status_code < 500, response.content
    assert "tenant_session" not in response.content.decode()


def test_platform_token_creates_org_token(organization: Organization) -> None:
    assert _create_org_token(platform_client(organization.owner), organization).status_code == 200


def test_platform_token_creates_event_token(organization: Organization) -> None:
    assert _create_event_token(platform_client(organization.owner), organization).status_code == 200
