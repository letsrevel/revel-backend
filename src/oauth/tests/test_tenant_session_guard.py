"""OAuth developer and consent routes refuse tenant-session access tokens (#1891)."""

import typing as t

import pytest

from accounts.models import RevelUser
from common.tests import test_not_tenant_session as shared
from common.tests.test_not_tenant_session import GUARD_BODY, platform_client, tenant_client
from events.models import OrganizationDomain
from oauth.models import OAuthApplication
from oauth.tests.test_apps_controller import CREATE
from oauth.tests.test_flow import authorize_query, pkce

pytestmark = pytest.mark.django_db

domain = shared.domain  # re-export the fixture

APP_ID = "00000000-0000-4000-8000-000000000000"

# (method, path, body)
ROUTES: list[tuple[str, str, dict[str, t.Any]]] = [
    ("post", "/api/oauth/authorize", {"allow": False}),
    ("post", "/api/oauth/apps/", CREATE),
    ("patch", f"/api/oauth/apps/{APP_ID}", {"name": "x"}),
    ("post", f"/api/oauth/apps/{APP_ID}/rotate-secret", {}),
    ("post", f"/api/oauth/apps/{APP_ID}/activate", {}),
]


def _verified(user: RevelUser) -> RevelUser:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    return user


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_tenant_token_is_refused(
    user: RevelUser,
    domain: OrganizationDomain,
    method: str,
    path: str,
    body: dict[str, t.Any],
) -> None:
    response = getattr(tenant_client(_verified(user)), method)(path, data=body, content_type="application/json")
    assert response.status_code == 403, response.content
    assert response.json() == GUARD_BODY


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_platform_token_is_not_refused_by_the_guard(
    user: RevelUser, method: str, path: str, body: dict[str, t.Any]
) -> None:
    response = getattr(platform_client(_verified(user)), method)(path, data=body, content_type="application/json")
    assert response.status_code != 403, response.content


def test_tenant_token_is_refused_on_auto_approved_authorize(
    user: RevelUser,
    domain: OrganizationDomain,
    public_oauth_app: OAuthApplication,
) -> None:
    """GET /authorize issues a code by itself for an app that needs no consent screen."""
    _verified(user)
    public_oauth_app.skip_authorization = True
    public_oauth_app.save(update_fields=["skip_authorization"])
    _, challenge = pkce()
    query = authorize_query(public_oauth_app, challenge, "org:read")
    refused = tenant_client(user).get("/api/oauth/authorize", query)
    assert refused.status_code == 403, refused.content
    assert refused.json() == GUARD_BODY
    allowed = platform_client(user).get("/api/oauth/authorize", query)
    assert allowed.status_code == 200, allowed.content
    assert "code=" in allowed.json()["redirect_to"]
