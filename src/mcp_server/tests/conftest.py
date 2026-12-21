"""MCP fixtures: the OAuth provider fixtures plus JSON-RPC helpers."""

import datetime as dt
import json
import typing as t
import uuid

import pytest
from django.test.client import Client
from django.utils import timezone
from oauth2_provider.models import AccessToken, set_token_value
from pytest_django.fixtures import Settings

from accounts.models import RevelUser
from events.models import Organization
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

if t.TYPE_CHECKING:
    from mcp_server.tests.catalog_world import World

ISSUER = "http://testserver"
ALL_SCOPES = (
    "org:read org:events org:tickets org:questionnaires org:announcements org:potluck org:members org:settings "
    "me:read me:potluck"
)


def make_token(
    user: RevelUser | None,
    app: OAuthApplication | None,
    scopes: str = ALL_SCOPES,
    *,
    resource: list[str] | None = None,
    expires_in: int = 3600,
) -> str:
    """Create a DOT access token row; return the raw bearer string."""
    raw = uuid.uuid4().hex
    token = AccessToken(
        user=user,
        application=app,
        scope=scopes,
        expires=timezone.now() + dt.timedelta(seconds=expires_in),
        resource=resource if resource is not None else [f"{ISSUER}/mcp"],
    )
    set_token_value(token, raw)
    token.save()
    return raw


class McpClient:
    """A tiny JSON-RPC client over Django's test client."""

    def __init__(self, token: str | None) -> None:
        self.client = Client()
        self.headers: dict[str, t.Any] = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        self._id = 0

    def raw(self, body: t.Any, **extra: t.Any) -> t.Any:
        data = body if isinstance(body, (str, bytes)) else json.dumps(body)
        return self.client.post("/mcp", data=data, content_type="application/json", **{**self.headers, **extra})

    def rpc(self, method: str, params: dict[str, t.Any] | None = None) -> dict[str, t.Any]:
        self._id += 1
        message: dict[str, t.Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        response = self.raw(message)
        assert response.status_code == 200, response.content
        return t.cast(dict[str, t.Any], response.json())

    def call(self, name: str, arguments: dict[str, t.Any] | None = None) -> dict[str, t.Any]:
        """``tools/call``; returns the JSON-RPC ``result``."""
        body = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        assert "result" in body, body
        return t.cast(dict[str, t.Any], body["result"])


@pytest.fixture(autouse=True)
def _throttling_on(settings: Settings) -> None:
    """The local ``.env`` may disable throttling; MCP tests run with it live, and clean buckets."""
    from django.core.cache import cache

    settings.DISABLE_THROTTLING = False
    settings.MCP_ENABLED = True
    settings.MCP_WRITE_TOOLS = True
    cache.clear()


@pytest.fixture
def verified_user(user: RevelUser) -> RevelUser:
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    return user


@pytest.fixture
def token(verified_user: RevelUser, oauth_app: OAuthApplication) -> str:  # noqa: F811
    """A valid app token bound to ``{ISSUER}/mcp``."""
    return make_token(verified_user, oauth_app)


@pytest.fixture
def mcp(token: str) -> McpClient:
    return McpClient(token)


@pytest.fixture
def world(mcp: McpClient, organization: Organization) -> "World":
    """A minimal organization built through the tools themselves."""
    from mcp_server.tests.catalog_world import build_world  # deferred: catalog_world imports McpClient from here

    return build_world(mcp, organization)
