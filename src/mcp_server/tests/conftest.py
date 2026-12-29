"""MCP fixtures: the OAuth provider fixtures plus JSON-RPC helpers."""

import contextlib
import dataclasses
import datetime as dt
import json
import typing as t
import uuid

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.test.client import Client
from django.utils import timezone, translation
from oauth2_provider.models import AccessToken, set_token_value
from pytest_django import DjangoDbBlocker
from pytest_django.fixtures import Settings

import conftest as root_conftest
from accounts.models import RevelUser
from common.tests.outbound_block import block_outbound
from events.models import Organization
from oauth.models import OAuthApplication
from oauth.scopes import SCOPES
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


REAL_COMMIT_FIXTURES = frozenset(
    {"transactional_db", "live_server", "django_db_reset_sequences", "django_db_serialized_rollback"}
)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Refuse a test that would destroy the shared world of the later tests.

    A real commit is cleaned up with a flush of all tables. A Django ``TestCase`` class closes the connection.
    """
    marker = item.get_closest_marker("django_db")
    transactional = marker is not None and (
        any(marker.args[:2]) or any(marker.kwargs.get(key) for key in ("transaction", "reset_sequences"))
    )
    cls = getattr(item, "cls", None)
    django_case = cls is not None and issubclass(cls, TransactionTestCase)  # the base of ``TestCase`` too
    if transactional or django_case or REAL_COMMIT_FIXTURES & set(getattr(item, "fixturenames", ())):
        pytest.fail(
            f"{item.nodeid} uses real commits (transaction=True) or a Django TestCase class. The tests in "
            "src/mcp_server/tests share one world in an open transaction, and this test would destroy it. Use a plain "
            "test with django_capture_on_commit_callbacks(execute=True), or move the test to another package.",
            pytrace=False,
        )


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


# --- the shared world -------------------------------------------------------------------------------------------
#
# The world costs 16 tool calls (0.8 s), so it is built once for the package, in a transaction that stays open. (A
# worker can build it a second time: pytest-django moves the tests without a database behind those of all packages.)
# Each test runs in a savepoint of that transaction and rolls its own changes back. The fixture is autouse, so every
# test of the package starts from the same rows, whichever tests ran before it.


#: The configured database (the development one on a laptop). Read at import, before pytest-django switches the name.
CONFIGURED_DATABASE = connection.settings_dict["NAME"]


def _world_settings(signing_key: str, signing_key_path: str) -> dict[str, t.Any]:
    """The settings that the function-scoped autouse fixtures give to a test (root and OAuth conftest, and this one)."""
    return {
        "CELERY_TASK_ALWAYS_EAGER": True,
        "CELERY_TASK_EAGER_PROPAGATES": True,
        "CACHES": {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "test-cache"}},
        "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
        "DISABLE_THROTTLING": False,
        "MCP_ENABLED": True,
        "MCP_WRITE_TOOLS": True,
        "OIDC_SIGNING_KEY_PATH": signing_key_path,
        "OAUTH_ISSUER": ISSUER,
        "FRONTEND_BASE_URL": "http://frontend.test",
        "OAUTH2_PROVIDER": {
            **django_settings.OAUTH2_PROVIDER,
            "OIDC_ENABLED": True,
            "DCR_ENABLED": True,
            "OIDC_RSA_PRIVATE_KEY": signing_key,
            "OIDC_ISS_ENDPOINT": ISSUER,
            "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": ISSUER,
            "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [ISSUER],
        },
    }


@contextlib.contextmanager
def _like_in_a_test(signing_key: str, signing_key_path: str) -> t.Iterator[None]:
    """The environment of a test. A package fixture runs before the function-scoped autouse fixtures set it."""
    with (
        pytest.MonkeyPatch.context() as patch,
        block_outbound(patch, "the build of the shared MCP world"),
        override_settings(**_world_settings(signing_key, signing_key_path)),
    ):
        for fixture in (
            root_conftest.mock_ip2location,
            root_conftest.increase_rate_limit,
            root_conftest.mock_telegram_send_message,
            root_conftest.mock_clamav,
        ):
            t.cast(t.Any, fixture).__wrapped__(patch)
        translation.activate("en")
        cache.clear()
        yield
        cache.clear()
        translation.activate("en")


@pytest.fixture(scope="package", autouse=True)
def _shared_world(
    django_db_setup: None,
    django_db_blocker: DjangoDbBlocker,
    rsa_private_key_pem: str,  # noqa: F811
    tmp_path_factory: pytest.TempPathFactory,
) -> t.Iterator[tuple["World", str] | None]:
    """The one world of this package, and the raw token of its owner. Use ``world`` in a test."""
    if connection.settings_dict["NAME"] == CONFIGURED_DATABASE:
        # No selected test uses the database, so pytest-django created no test database: never write to the real one.
        yield None
        return

    from mcp_server.tests.catalog_world import build_world  # deferred: catalog_world imports McpClient from here

    key_path = tmp_path_factory.mktemp("mcp-world") / "oidc.pem"
    key_path.write_text(rsa_private_key_pem)
    with django_db_blocker.unblock(), transaction.atomic():
        with _like_in_a_test(rsa_private_key_pem, str(key_path)):
            # Its own owner and slug: the root ``user`` and ``organization`` can exist next to it.
            owner = root_conftest.RevelUserFactory()(
                username="world@example.com", email="world@example.com", email_verified=True
            )
            app = OAuthApplication.objects.create(
                user=owner,
                name="World App",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                redirect_uris="https://app.example/cb",
                allowed_scopes=sorted(SCOPES),
                registration_source=OAuthApplication.RegistrationSource.MANUAL,
            )
            organization = Organization.objects.create(name="World Organization", slug="world-org", owner=owner)
            raw = make_token(owner, app)
            shared = build_world(McpClient(raw), organization)
        # The commit callbacks of the build belong to no test: drop them, so that no test can run them.
        connection.run_on_commit = []
        with django_db_blocker.block():
            yield shared, raw
        transaction.set_rollback(True)


@pytest.fixture(autouse=True)
def _world_survives(_shared_world: tuple["World", str] | None) -> t.Iterator[None]:
    """Fail the test that closes the connection. Without this it passes, and every later test of the package fails."""
    yield
    raw = connection.connection
    if _shared_world is not None and (connection.closed_in_transaction or raw is None or raw.closed):
        pytest.fail("This test closed the database connection, and the shared MCP world with it.", pytrace=False)


def _uses_world(request: pytest.FixtureRequest) -> bool:
    return "world" in request.fixturenames


@pytest.fixture
def user(request: pytest.FixtureRequest, revel_user_factory: root_conftest.RevelUserFactory) -> RevelUser:
    """The root ``user``; in a test that uses ``world``, the owner of the world."""
    if _uses_world(request):
        return t.cast(RevelUser, request.getfixturevalue("world").org.owner)
    return revel_user_factory(username="testuser@example.com", email="testuser@example.com")


@pytest.fixture
def organization(request: pytest.FixtureRequest, user: RevelUser) -> Organization:
    """The root ``organization``; in a test that uses ``world``, the organization of the world."""
    if _uses_world(request):
        return t.cast(Organization, request.getfixturevalue("world").org)
    return Organization.objects.create(name="Test Organization", slug="test-org", owner=user)


@pytest.fixture
def world(_shared_world: tuple["World", str] | None, db: None) -> "World":
    """A minimal organization built through the tools themselves. The changes of a test are rolled back after it."""
    assert _shared_world is not None, "no test database"
    shared, raw = _shared_world
    org = Organization.objects.select_related("owner").get(pk=shared.org.pk)
    return dataclasses.replace(shared, mcp=McpClient(raw), org=org)
