"""OAuth developer and consent routes refuse impersonation access tokens."""

import typing as t

import pytest

from accounts.models import RevelUser
from common.tests.test_not_impersonated import GUARD_MESSAGE, impersonated_client, normal_client
from oauth.models import OAuthApplication
from oauth.tests.test_apps_controller import CREATE
from oauth.tests.test_flow import authorize_query, pkce

pytestmark = pytest.mark.django_db

ROUTES: list[tuple[str, dict[str, t.Any]]] = [
    ("/api/oauth/authorize", {"allow": False}),
    ("/api/oauth/apps/", CREATE),
    ("/api/oauth/apps/00000000-0000-4000-8000-000000000000/rotate-secret", {}),
    ("/api/oauth/apps/00000000-0000-4000-8000-000000000000/activate", {}),
]


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_impersonated_token_is_refused(
    user: RevelUser, superuser: RevelUser, path: str, body: dict[str, t.Any]
) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).post(path, data=body, content_type="application/json")
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


def test_impersonated_token_is_refused_on_app_update(user: RevelUser, superuser: RevelUser) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).patch(
        "/api/oauth/apps/00000000-0000-4000-8000-000000000000", data={"name": "x"}, content_type="application/json"
    )
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


@pytest.mark.parametrize(("path", "body"), ROUTES)
def test_normal_token_is_not_refused_by_the_guard(user: RevelUser, path: str, body: dict[str, t.Any]) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = normal_client(user).post(path, data=body, content_type="application/json")
    assert GUARD_MESSAGE not in response.content.decode()
    assert response.status_code != 403


def test_impersonated_token_is_refused_on_auto_approved_authorize(
    user: RevelUser, superuser: RevelUser, public_oauth_app: OAuthApplication
) -> None:
    """GET /authorize issues a code by itself for an app that needs no consent screen."""
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    public_oauth_app.skip_authorization = True
    public_oauth_app.save(update_fields=["skip_authorization"])
    _, challenge = pkce()
    query = authorize_query(public_oauth_app, challenge, "org:read")
    refused = impersonated_client(user, superuser).get("/api/oauth/authorize", query)
    assert refused.status_code == 403, refused.content
    assert refused.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}
    allowed = normal_client(user).get("/api/oauth/authorize", query)
    assert allowed.status_code == 200, allowed.content
    assert "code=" in allowed.json()["redirect_to"]


APP_ID = "00000000-0000-4000-8000-000000000000"


def test_impersonated_token_is_refused_on_app_delete(user: RevelUser, superuser: RevelUser) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).delete(f"/api/oauth/apps/{APP_ID}")
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


def test_impersonated_token_is_refused_on_logo_upload(user: RevelUser, superuser: RevelUser) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = impersonated_client(user, superuser).post(f"/api/oauth/apps/{APP_ID}/logo")
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


def test_normal_token_is_not_refused_on_app_delete(user: RevelUser) -> None:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    response = normal_client(user).delete(f"/api/oauth/apps/{APP_ID}")
    assert GUARD_MESSAGE not in response.content.decode()
    assert response.status_code == 404
