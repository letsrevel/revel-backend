"""Tests for the OIDC start/callback/exchange endpoints."""

import json
import typing as t
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.token_blacklist.models import BlacklistedToken

from accounts.exceptions import OIDCLoginError
from accounts.jwt import create_oidc_login_token, validate_oidc_login_token
from accounts.models import RevelUser
from accounts.service import oidc as oidc_service
from accounts.service.oidc import OIDCLoginStart
from common.models import SiteSettings
from revel.oidc_config import OIDCProviderConfig

pytestmark = pytest.mark.django_db

GOOGLE = OIDCProviderConfig(
    key="google", name="Google", issuer="https://accounts.google.com", client_id="c", client_secret="s"
)


@pytest.fixture(autouse=True)
def _settings(settings: t.Any, db: None) -> None:
    settings.OIDC_PROVIDERS = (GOOGLE,)
    # The redirects must follow the runtime SiteSettings value, not the env default.
    settings.FRONTEND_BASE_URL = "https://stale-env.example.test"
    site = SiteSettings.get_solo()
    site.frontend_base_url = "https://app.example.test"
    site.save(update_fields=["frontend_base_url"])


def _seed_state_cookie(client: Client, state: str = "s") -> None:
    """Visit the start route (with ``begin_login`` patched) so the state cookie lands on the client.

    The Django test client persists cookies across requests, mirroring how a real browser
    carries the ``oidc_state`` cookie from ``/start`` to ``/callback``.
    """
    with patch(
        "accounts.service.oidc.begin_login", return_value=OIDCLoginStart(url="https://idp.test/auth", state=state)
    ):
        client.get(reverse("api:oidc_start", kwargs={"provider": "google"}))


def test_start_redirects_to_idp(client: Client) -> None:
    start = OIDCLoginStart(url="https://idp.test/auth?x=1", state="s")
    with patch("accounts.service.oidc.begin_login", return_value=start) as begin:
        response = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}), {"return_url": "/events/1"})
    assert response.status_code == 302
    assert response["Location"] == "https://idp.test/auth?x=1"
    begin.assert_called_once_with(GOOGLE, "/events/1", tenant_host=None, binding_hash=None)
    cookie = response.cookies["oidc_state"]
    assert cookie.value == "s"
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/api/auth/oidc"


def test_start_unknown_provider_redirects_to_login(client: Client) -> None:
    """A stale or removed provider key is a browser navigation too: login page, not a JSON 404."""
    response = client.get(reverse("api:oidc_start", kwargs={"provider": "nope"}))
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_provider"


def test_start_provider_key_is_bounded(client: Client) -> None:
    """Keys are validated against the same pattern as ``OIDC_PROVIDERS`` (no unbounded str params)."""
    assert client.get(reverse("api:oidc_start", kwargs={"provider": "Google"})).status_code == 422
    assert client.get(reverse("api:oidc_start", kwargs={"provider": "a" * 65})).status_code == 422


def test_start_provider_failure_redirects_to_login(client: Client) -> None:
    """A discovery failure on /start is a browser navigation too — it must not answer with JSON."""
    with patch("accounts.service.oidc.begin_login", side_effect=OIDCLoginError("provider")):
        response = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}))
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_provider"


def test_callback_success_redirects_to_frontend(client: Client) -> None:
    _seed_state_cookie(client, state="s")
    with patch("accounts.service.oidc.complete_login", return_value="one.time.token") as complete:
        response = client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "s"})
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/auth/callback?token=one.time.token"
    complete.assert_called_once_with(GOOGLE, "c", "s")
    assert response.cookies["oidc_state"]["max-age"] == 0


def test_callback_idp_error_redirects_denied(client: Client) -> None:
    with patch("accounts.service.oidc.complete_login") as complete:
        response = client.get(
            reverse("api:oidc_callback", kwargs={"provider": "google"}), {"error": "access_denied", "state": "s"}
        )
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_denied"
    complete.assert_not_called()


def test_callback_missing_code_is_state_error(client: Client) -> None:
    response = client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), {"state": "s"})
    assert response["Location"] == "https://app.example.test/login?error=oidc_state"


def test_callback_without_state_cookie_is_state_error(client: Client) -> None:
    with patch("accounts.service.oidc.complete_login") as complete:
        response = client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "s"})
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_state"
    complete.assert_not_called()


def test_callback_with_mismatched_state_cookie_is_state_error(client: Client) -> None:
    _seed_state_cookie(client, state="cookie-state")
    with patch("accounts.service.oidc.complete_login") as complete:
        response = client.get(
            reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "different-state"}
        )
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_state"
    complete.assert_not_called()


def test_callback_non_ascii_state_is_state_error(client: Client) -> None:
    """``secrets.compare_digest`` raises on non-ASCII input; that must not surface as a 500."""
    _seed_state_cookie(client, state="s")
    with patch("accounts.service.oidc.complete_login") as complete:
        response = client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "é"})
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_state"
    complete.assert_not_called()


def test_callback_oversized_state_rejected(client: Client) -> None:
    response = client.get(
        reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "s" * 257}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("code", ["state", "provider", "unverified_email", "no_email", "banned", "inactive"])
def test_callback_login_error_codes(client: Client, code: str) -> None:
    _seed_state_cookie(client, state="s")
    with patch("accounts.service.oidc.complete_login", side_effect=OIDCLoginError(code)):  # type: ignore[arg-type]
        response = client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": "s"})
    assert response.status_code == 302
    assert response["Location"] == f"https://app.example.test/login?error=oidc_{code}"
    assert response.cookies["oidc_state"]["max-age"] == 0


def test_callback_unknown_provider_redirects_to_login(client: Client) -> None:
    _seed_state_cookie(client, state="s")
    response = client.get(reverse("api:oidc_callback", kwargs={"provider": "nope"}), {"code": "c", "state": "s"})
    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_provider"
    assert response.cookies["oidc_state"]["max-age"] == 0


def test_exchange_returns_pair(client: Client, user: RevelUser) -> None:
    token = create_oidc_login_token(user_id=str(user.id), return_url="/events/1", jti="j1")
    response = client.post(
        reverse("api:oidc_exchange"), data=json.dumps({"token": token}), content_type="application/json"
    )
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"username", "access", "refresh", "return_url"}
    assert data["username"] == user.username
    assert data["return_url"] == "/events/1"


def test_exchange_accepts_token_carrying_longest_allowed_return_url(client: Client, user: RevelUser) -> None:
    """A 2048-char return_url passes safe_return_url; the JWT carrying it must still fit the token bound."""
    return_url = "/" + "x" * 2047
    token = create_oidc_login_token(user_id=str(user.id), return_url=return_url, jti="j-long")
    assert len(token) > 2048  # the old 2048 token cap would have rejected this at the schema
    response = client.post(
        reverse("api:oidc_exchange"), data=json.dumps({"token": token}), content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json()["return_url"] == return_url


def test_exchange_is_single_use(client: Client, user: RevelUser) -> None:
    token = create_oidc_login_token(user_id=str(user.id), return_url="/", jti="j2")
    body = json.dumps({"token": token})
    assert client.post(reverse("api:oidc_exchange"), data=body, content_type="application/json").status_code == 200
    second = client.post(reverse("api:oidc_exchange"), data=body, content_type="application/json")
    assert second.status_code == 401
    assert "detail" in second.json()


def test_exchange_invalid_token_401(client: Client) -> None:
    response = client.post(
        reverse("api:oidc_exchange"), data=json.dumps({"token": "nope"}), content_type="application/json"
    )
    assert response.status_code == 401


def test_redirect_routes_not_in_openapi(client: Client) -> None:
    paths = client.get("/api/openapi.json").json()["paths"]
    assert "/api/auth/oidc/{provider}/start" not in paths
    assert "/api/auth/oidc/{provider}/callback" not in paths
    assert "/api/auth/oidc/exchange" in paths


# --- exchange binding (#1897) ----------------------------------------------------------------------------------

SECRET = "browser-secret-1"  # noqa: S105 - a test value
OTHER_SECRET = "browser-secret-2"  # noqa: S105 - a test value
DISCOVERY = oidc_service.DiscoveryDocument(
    issuer="https://accounts.google.com",
    authorization_endpoint="https://idp.test/auth",
    token_endpoint="https://idp.test/token",  # noqa: S106
    jwks_uri="https://idp.test/jwks",
)


def _login_token(client: Client, user: RevelUser, secret: str | None) -> str:
    """Real start (with the hash of ``secret``) + callback; return the platform hand-off token."""
    params = {"binding_hash": oidc_service._binding(secret)} if secret is not None else {}
    with patch.object(oidc_service, "discovery", return_value=DISCOVERY):
        started = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}), params)
    assert started.status_code == 302
    state = parse_qs(urlparse(started["Location"]).query)["state"][0]
    claims = oidc_service.OIDCClaims(sub=f"sub-{user.pk}", email=user.email, email_verified=True)
    with (
        patch.object(oidc_service, "_exchange_code", return_value="id-token"),
        patch.object(oidc_service, "_verify_id_token", return_value=claims),
    ):
        callback = client.get(
            reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": state}
        )
    assert callback.status_code == 302
    return str(parse_qs(urlparse(callback["Location"]).query)["token"][0])


def _exchange(client: Client, token: str, binding: str | None = None) -> t.Any:
    body: dict[str, str] = {"token": token}
    if binding is not None:
        body["binding"] = binding
    return client.post(reverse("api:oidc_exchange"), data=json.dumps(body), content_type="application/json")


def test_start_stores_a_valid_binding_hash(client: Client) -> None:
    binding_hash = oidc_service._binding(SECRET)
    with patch.object(oidc_service, "discovery", return_value=DISCOVERY):
        response = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}), {"binding_hash": binding_hash})

    state = parse_qs(urlparse(response["Location"]).query)["state"][0]
    assert cache.get(oidc_service._state_key(state))["exchange_binding"] == binding_hash


@pytest.mark.parametrize("bad", ["A" * 64, "a" * 63, "a" * 65, "a" * 200, "g" * 64, "é" * 64, "a" * 64 + "\n"])
def test_start_refuses_a_malformed_binding_hash_and_writes_no_state(client: Client, bad: str) -> None:
    cache.clear()
    with patch.object(oidc_service, "discovery", return_value=DISCOVERY) as discovery:
        response = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}), {"binding_hash": bad})

    assert response.status_code == 302
    assert response["Location"] == "https://app.example.test/login?error=oidc_state"
    assert "oidc_state" not in response.cookies or response.cookies["oidc_state"]["max-age"] == 0
    discovery.assert_not_called()


def test_platform_exchange_with_the_right_secret_succeeds(client: Client, user: RevelUser) -> None:
    token = _login_token(client, user, SECRET)

    assert validate_oidc_login_token(token).exchange_binding == oidc_service._binding(SECRET)
    response = _exchange(client, token, SECRET)
    assert response.status_code == 200
    assert response.json()["username"] == user.username


@pytest.mark.parametrize("binding", [None, OTHER_SECRET, "", "é"])
def test_platform_exchange_refusal_burns_the_token(
    client: Client, user: RevelUser, binding: str | None
) -> None:
    token = _login_token(client, user, SECRET)

    refused = _exchange(client, token, binding)

    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid login token."
    assert BlacklistedToken.objects.filter(token__jti=validate_oidc_login_token(token).jti).exists()
    # The holder of the right secret cannot redeem it afterwards either: a refused hand-off is dead.
    assert _exchange(client, token, SECRET).status_code == 401


def test_platform_exchange_refuses_the_secret_of_another_attempt(client: Client, user: RevelUser) -> None:
    victim = _login_token(client, user, SECRET)
    attacker_secret = "attacker-secret"  # noqa: S105 - a test value
    _login_token(Client(), user, attacker_secret)

    assert _exchange(client, victim, attacker_secret).status_code == 401
    assert _exchange(client, victim, SECRET).status_code == 401  # burned by the refusal


def test_unbound_token_is_accepted_when_the_flag_is_off(client: Client, user: RevelUser) -> None:
    token = create_oidc_login_token(user_id=str(user.id), return_url="/", jti="nb1")

    assert _exchange(client, token).status_code == 200
    token = create_oidc_login_token(user_id=str(user.id), return_url="/", jti="nb2")
    assert _exchange(client, token, SECRET).status_code == 200


def test_unbound_token_is_refused_when_the_flag_is_on(client: Client, user: RevelUser, settings: t.Any) -> None:
    settings.OIDC_EXCHANGE_REQUIRE_BINDING = True
    token = create_oidc_login_token(user_id=str(user.id), return_url="/", jti="nb3")

    refused = _exchange(client, token, SECRET)

    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid login token."
    assert BlacklistedToken.objects.filter(token__jti="nb3").exists()


def test_bound_token_is_accepted_when_the_flag_is_on(client: Client, user: RevelUser, settings: t.Any) -> None:
    settings.OIDC_EXCHANGE_REQUIRE_BINDING = True

    assert _exchange(client, _login_token(client, user, SECRET), SECRET).status_code == 200


def test_old_shape_token_has_no_binding_claim(user: RevelUser) -> None:
    token = create_oidc_login_token(user_id=str(user.id), return_url="/", jti="nb4")

    assert "exchange_binding" not in jwt.decode(token, options={"verify_signature": False})


# --- login error destination (return host) ---------------------------------------------------------------------


def test_start_failure_on_a_platform_flow_still_clears_the_return_host_cookie(client: Client) -> None:
    response = client.get(reverse("api:oidc_start", kwargs={"provider": "nope"}))

    assert response["Location"] == "https://app.example.test/login?error=oidc_provider"
    assert response.cookies["oidc_return_host"]["max-age"] == 0


def test_platform_start_clears_a_stale_return_host_cookie(client: Client) -> None:
    """A platform sign-in must not inherit the return host of an earlier, abandoned custom-domain sign-in."""
    client.cookies["oidc_return_host"] = "stale.example.org"
    start = OIDCLoginStart(url="https://idp.test/auth", state="s")
    with patch("accounts.service.oidc.begin_login", return_value=start):
        response = client.get(reverse("api:oidc_start", kwargs={"provider": "google"}))
    cookie = response.cookies["oidc_return_host"]
    assert cookie.value == ""
    assert cookie["max-age"] == 0
    assert cookie["path"] == "/api/auth/oidc"
