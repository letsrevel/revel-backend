"""Gating (flags) and authentication of ``/mcp``."""

import typing as t

import pytest
from django.test.client import Client
from ninja_jwt.tokens import RefreshToken
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from mcp_server.tests.conftest import ISSUER, McpClient, make_token
from oauth.models import OAuthApplication

pytestmark = pytest.mark.django_db

PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
METADATA = "/.well-known/oauth-protected-resource/mcp"
CHALLENGE_NO_TOKEN = f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource/mcp"'
CHALLENGE_BAD_TOKEN = (
    f'Bearer error="invalid_token", resource_metadata="{ISSUER}/.well-known/oauth-protected-resource/mcp"'
)


def test_disabled_flag_is_404(settings: Settings, mcp: McpClient) -> None:
    settings.MCP_ENABLED = False
    response = mcp.raw(PING)
    assert response.status_code == 404
    assert response.content == b""
    assert Client().get(METADATA).status_code == 404


def test_metadata_404_is_not_cached(settings: Settings) -> None:
    settings.MCP_ENABLED = False
    off = Client().get(METADATA)
    assert off.status_code == 404
    assert "no-store" in off["Cache-Control"]
    assert "max-age=3600" not in off["Cache-Control"]
    settings.MCP_ENABLED = True
    on = Client().get(METADATA)
    assert on.status_code == 200
    assert "max-age=3600" in on["Cache-Control"]


def test_provider_off_is_404(settings: Settings, mcp: McpClient) -> None:
    settings.OIDC_SIGNING_KEY_PATH = ""
    assert mcp.raw(PING).status_code == 404
    assert Client().get(METADATA).status_code == 404


def test_disabled_check_runs_before_method_and_auth(settings: Settings) -> None:
    settings.MCP_ENABLED = False
    assert Client().get("/mcp").status_code == 404
    assert McpClient(None).raw(PING).status_code == 404


def test_features_mcp_in_version(settings: Settings, client: Client) -> None:
    assert client.get("/api/version").json()["features"]["mcp"] is True
    settings.MCP_ENABLED = False
    assert client.get("/api/version").json()["features"]["mcp"] is False
    settings.MCP_ENABLED = True
    settings.OIDC_SIGNING_KEY_PATH = ""
    assert client.get("/api/version").json()["features"]["mcp"] is False


def test_metadata_document(client: Client) -> None:
    body = client.get(METADATA).json()
    assert body["resource"] == f"{ISSUER}/mcp"
    assert body["authorization_servers"] == [ISSUER]
    assert "org:read" in body["scopes_supported"]
    root = client.get("/.well-known/oauth-protected-resource").json()
    assert root["resource"] == ISSUER
    assert root["scopes_supported"] == body["scopes_supported"]


def test_no_header_is_401_with_challenge() -> None:
    response = McpClient(None).raw(PING)
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == CHALLENGE_NO_TOKEN
    assert response.json() == {"detail": "Authentication credentials were not provided."}


def test_garbage_token_is_401() -> None:
    response = McpClient("garbage").raw(PING)
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == CHALLENGE_BAD_TOKEN
    assert "error" not in response.json()


def test_non_bearer_scheme_is_401() -> None:
    response = Client().post("/mcp", data=PING, content_type="application/json", HTTP_AUTHORIZATION="Basic abc")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == CHALLENGE_BAD_TOKEN


def test_session_jwt_is_401(verified_user: RevelUser) -> None:
    jwt = str(RefreshToken.for_user(verified_user).access_token)  # type: ignore[attr-defined]
    response = McpClient(jwt).raw(PING)
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == CHALLENGE_BAD_TOKEN


def test_impersonation_jwt_is_401(verified_user: RevelUser) -> None:
    access = RefreshToken.for_user(verified_user).access_token  # type: ignore[attr-defined]
    access["impersonated_by"] = "00000000-0000-0000-0000-000000000000"
    response = McpClient(str(access)).raw(PING)
    assert response.status_code == 401


def test_token_bound_elsewhere_is_401(verified_user: RevelUser, oauth_app: OAuthApplication) -> None:
    other = make_token(verified_user, oauth_app, resource=["http://testserver/somewhere-else"])
    assert McpClient(other).raw(PING).status_code == 401


def test_valid_app_token_is_200(mcp: McpClient) -> None:
    assert mcp.raw(PING).status_code == 200


def test_unverified_user_is_401(user: RevelUser, oauth_app: OAuthApplication) -> None:
    user.email_verified = False
    user.save(update_fields=["email_verified"])
    assert McpClient(make_token(user, oauth_app)).raw(PING).status_code == 401


def test_csrf_not_enforced(mcp: McpClient) -> None:
    client = Client(enforce_csrf_checks=True)
    response = client.post("/mcp", data=PING, content_type="application/json", **mcp.headers)
    assert response.status_code == 200
    assert t.cast(t.Any, response.json())["result"] == {}
