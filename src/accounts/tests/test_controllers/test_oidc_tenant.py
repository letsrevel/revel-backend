"""OIDC sign-in started on a custom domain: start, callback, platform confirm step, exchange and 2FA (#1891)."""

import json
import typing as t
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from django.core.cache import cache
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja.errors import HttpError
from ninja_extra.exceptions import AuthenticationFailed
from ninja_jwt.token_blacklist.models import BlacklistedToken
from ninja_jwt.tokens import AccessToken, RefreshToken

from accounts.jwt import (
    OIDCLoginTenantPayload,
    create_oidc_confirm_tenant_token,
    create_oidc_login_tenant_token,
    create_oidc_login_token,
    validate_oidc_exchange_token,
    validate_oidc_login_token,
    validate_otp_jwt,
)
from accounts.models import ExternalIdentity, RevelUser
from accounts.service import auth as auth_service
from accounts.service import oidc as oidc_service
from common.models import SiteSettings
from events.models import Organization, OrganizationDomain
from events.service import custom_domain_service
from revel.oidc_config import OIDCProviderConfig

pytestmark = pytest.mark.django_db

GOOGLE = OIDCProviderConfig(
    key="google", name="Google", issuer="https://accounts.google.com", client_id="cid", client_secret="s"
)
DISCOVERY = oidc_service.DiscoveryDocument(
    issuer="https://accounts.google.com",
    authorization_endpoint="https://idp.test/auth",
    token_endpoint="https://idp.test/token",  # noqa: S106
    jwks_uri="https://idp.test/jwks",
)
HOST = "events.example.com"
TENANT_ORIGIN = f"https://{HOST}"
OTHER_ORIGIN = "https://other.example.org"
PLATFORM = "https://app.example.test"
EMAIL = "sso-user@example.com"


@pytest.fixture(autouse=True)
def _settings(settings: t.Any) -> None:
    settings.OIDC_PROVIDERS = (GOOGLE,)
    settings.BASE_URL = "https://api.example.test"
    site = SiteSettings.get_solo()
    site.frontend_base_url = PLATFORM
    site.save(update_fields=["frontend_base_url"])
    cache.clear()


@pytest.fixture
def org(django_user_model: type[RevelUser]) -> Organization:
    owner = django_user_model.objects.create_user(username="tenant_owner", email="tenant_owner@example.com")
    return Organization.objects.create(name="Tenant Org", slug="tenant-org", owner=owner, custom_domain_enabled=True)


@pytest.fixture
def domain(org: Organization) -> OrganizationDomain:
    """An ACTIVE domain that was verified an hour ago."""
    row = OrganizationDomain.objects.create(organization=org, hostname=HOST, cloudflare_hostname_id="cf-1")
    custom_domain_service.activate_domain(row)
    OrganizationDomain.objects.filter(pk=row.pk).update(verified_at=timezone.now() - timedelta(hours=1))
    cache.clear()
    return row


@pytest.fixture
def sso_user() -> RevelUser:
    return RevelUser.objects.create_user(username=EMAIL, email=EMAIL, email_verified=True)


def _kill(domain: OrganizationDomain) -> None:
    """Take the domain down (the kill switch), as the tenant resolution sees it."""
    Organization.objects.filter(pk=domain.organization_id).update(custom_domain_enabled=False)
    cache.clear()


def _start(
    client: Client, host: str | None = HOST, return_url: str = "/events/1", binding_hash: str | None = None
) -> t.Any:
    params: dict[str, str] = {"return_url": return_url}
    if host is not None:
        params["return_host"] = host
    if binding_hash is not None:
        params["binding_hash"] = binding_hash
    with patch.object(oidc_service, "discovery", return_value=DISCOVERY):
        return client.get(reverse("api:oidc_start", kwargs={"provider": "google"}), params)


def _callback(client: Client, state: str, user: RevelUser) -> t.Any:
    claims = oidc_service.OIDCClaims(sub=f"sub-{user.pk}", email=user.email, email_verified=True)
    with (
        patch.object(oidc_service, "_exchange_code", return_value="id-token") as exchange,
        patch.object(oidc_service, "_verify_id_token", return_value=claims),
    ):
        response = client.get(
            reverse("api:oidc_callback", kwargs={"provider": "google"}), {"code": "c", "state": state}
        )
    response.exchange_mock = exchange  # type: ignore[attr-defined]
    return response


def _state_of(start_response: t.Any) -> str:
    return str(parse_qs(urlparse(start_response["Location"]).query)["state"][0])


def _pending(client: Client, user: RevelUser, binding_hash: str | None = None) -> str:
    """Run start + callback on the tenant host; return the pending token from the confirm redirect."""
    state = _state_of(_start(client, binding_hash=binding_hash))
    response = _callback(client, state, user)
    assert response.status_code == 302
    return str(parse_qs(urlparse(response["Location"]).query)["token"][0])


def _post(client: Client, name: str, token: str, origin: str | None = PLATFORM) -> t.Any:
    headers = {"Origin": origin} if origin else {}
    return client.post(
        reverse(f"api:{name}"), data=json.dumps({"token": token}), content_type="application/json", headers=headers
    )


def _confirm_token(client: Client, user: RevelUser, binding_hash: str | None = None) -> str:
    """Pending token -> confirm -> the hand-off token in the tenant redirect URL."""
    response = _post(client, "oidc_confirm", _pending(client, user, binding_hash))
    assert response.status_code == 200, response.content
    return str(parse_qs(urlparse(response.json()["redirect_url"]).query)["token"][0])


def _exchange(client: Client, token: str, origin: str | None = None, binding: str | None = None) -> t.Any:
    body: dict[str, str] = {"token": token}
    if binding is not None:
        body["binding"] = binding
    headers = {"Origin": origin} if origin else {}
    return client.post(
        reverse("api:oidc_exchange"), data=json.dumps(body), content_type="application/json", headers=headers
    )


# --- start -----------------------------------------------------------------------------------------------------


def test_start_with_active_host_asks_for_account_chooser_and_stores_host(
    client: Client, domain: OrganizationDomain
) -> None:
    response = _start(client)

    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["prompt"] == ["select_account"]
    assert cache.get(oidc_service._state_key(query["state"][0]))["tenant_host"] == HOST


def test_start_without_host_is_platform_flow(client: Client, domain: OrganizationDomain) -> None:
    response = _start(client, host=None)

    query = parse_qs(urlparse(response["Location"]).query)
    assert "prompt" not in query
    assert "tenant_host" not in cache.get(oidc_service._state_key(query["state"][0]))


@pytest.mark.parametrize("kind", ["unknown", "pending", "kill_switch_off", "garbage"])
def test_start_with_inactive_host_goes_to_platform_login(client: Client, org: Organization, kind: str) -> None:
    host = "not a host!" if kind == "garbage" else HOST
    if kind == "pending":
        OrganizationDomain.objects.create(organization=org, hostname=HOST)
    if kind == "kill_switch_off":
        row = OrganizationDomain.objects.create(organization=org, hostname=HOST, cloudflare_hostname_id="cf-1")
        custom_domain_service.activate_domain(row)
        _kill(row)
    cache.clear()

    response = _start(client, host=host)

    assert response.status_code == 302
    assert response["Location"] == f"{PLATFORM}/login?error=oidc_state"
    assert "oidc_state" not in response.cookies or response.cookies["oidc_state"]["max-age"] == 0


# --- callback --------------------------------------------------------------------------------------------------


def test_callback_tenant_redirects_to_platform_confirm_page(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    response = _callback(client, _state_of(_start(client)), sso_user)

    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{PLATFORM}/auth/oidc/confirm"
    assert sso_user.email not in response["Location"]
    cookie = response.cookies["oidc_confirm"]
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/api/auth/oidc"
    assert int(cookie["max-age"]) == 300
    assert response["Referrer-Policy"] == "no-referrer"
    assert response["Cache-Control"] == "no-store"
    assert response.cookies["oidc_state"]["max-age"] == 0


def test_callback_platform_flow_unchanged_but_no_referrer(client: Client, sso_user: RevelUser) -> None:
    response = _callback(client, _state_of(_start(client, host=None)), sso_user)

    assert response["Location"].startswith(f"{PLATFORM}/auth/callback?token=")
    assert "oidc_confirm" not in response.cookies
    assert response["Referrer-Policy"] == "no-referrer"
    assert validate_oidc_login_token(parse_qs(urlparse(response["Location"]).query)["token"][0]).type == "oidc-login"


def test_callback_after_domain_died_does_nothing(client: Client, domain: OrganizationDomain) -> None:
    state = _state_of(_start(client))
    _kill(domain)
    user = RevelUser(username=EMAIL, email=EMAIL)

    response = _callback(client, state, user)

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_state"
    response.exchange_mock.assert_not_called()
    assert not RevelUser.objects.filter(username=EMAIL).exists()


@pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
def test_callback_refuses_staff_on_tenant_flow(client: Client, domain: OrganizationDomain, flag: str) -> None:
    staff = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, email_verified=True)
    RevelUser.objects.filter(pk=staff.pk).update(**{flag: True})
    staff.refresh_from_db()

    response = _callback(client, _state_of(_start(client)), staff)

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_staff_tenant"
    assert "oidc_confirm" not in response.cookies
    assert not ExternalIdentity.objects.filter(user=staff).exists()  # refused before the identity is linked


def test_callback_refuses_staff_with_an_existing_identity(client: Client, domain: OrganizationDomain) -> None:
    """The identity branch of ``_resolve_user`` refuses too, and leaves the account and its identity as they were."""
    staff = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, email_verified=True)
    RevelUser.objects.filter(pk=staff.pk).update(is_staff=True)
    staff.refresh_from_db()
    identity = ExternalIdentity.objects.create(user=staff, provider="google", subject=f"sub-{staff.pk}", email=EMAIL)
    before = RevelUser.objects.values().get(pk=staff.pk)

    response = _callback(client, _state_of(_start(client)), staff)

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_staff_tenant"
    assert "oidc_confirm" not in response.cookies
    assert RevelUser.objects.values().get(pk=staff.pk) == before
    assert list(ExternalIdentity.objects.filter(user=staff)) == [identity]


def test_callback_staff_refusal_leaves_unverified_account_unchanged(client: Client, domain: OrganizationDomain) -> None:
    """The refusal comes before adoption, so the password and the 2FA setting survive."""
    staff = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, password="pw-123456!", email_verified=False)
    RevelUser.objects.filter(pk=staff.pk).update(is_staff=True, totp_active=True)
    staff.refresh_from_db()

    response = _callback(client, _state_of(_start(client)), staff)

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_staff_tenant"
    staff.refresh_from_db()
    assert staff.has_usable_password()
    assert staff.totp_active
    assert not staff.email_verified
    assert not ExternalIdentity.objects.filter(user=staff).exists()


# --- describe / confirm ----------------------------------------------------------------------------------------


def test_describe_returns_host_org_and_email_without_consuming(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    token = _pending(client, sso_user)

    first = _post(client, "oidc_confirm_describe", token)
    second = _post(client, "oidc_confirm_describe", token)

    assert first.status_code == 200
    assert first.json() == {"tenant_host": HOST, "organization_name": "Tenant Org", "email": EMAIL}
    assert second.status_code == 200
    assert _post(client, "oidc_confirm", token).status_code == 200


@pytest.mark.parametrize("route", ["oidc_confirm_describe", "oidc_confirm"])
@pytest.mark.parametrize(
    "case", ["no_origin", "tenant_origin", "no_cookie", "wrong_cookie", "platform_type", "expired", "dead_host"]
)
def test_confirm_checks(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, route: str, case: str, settings: t.Any
) -> None:
    token = _pending(client, sso_user)
    origin: str | None = PLATFORM
    if case == "no_origin":
        origin = None
    elif case == "tenant_origin":
        origin = TENANT_ORIGIN
    elif case == "no_cookie":
        client.cookies.pop("oidc_confirm")
    elif case == "wrong_cookie":
        client.cookies["oidc_confirm"] = "something-else"
    elif case == "platform_type":
        token = create_oidc_login_token(user_id=str(sso_user.pk), return_url="/", jti="p1")
    elif case == "expired":
        # The real binding of the browser cookie, so expiry is the only failing condition.
        with patch("accounts.jwt.OIDC_CONFIRM_TOKEN_LIFETIME", timedelta(seconds=-1)):
            token = create_oidc_confirm_tenant_token(
                user_id=str(sso_user.pk),
                return_url="/",
                tenant_host=HOST,
                binding=oidc_service._binding(client.cookies["oidc_confirm"].value),
                jti="e1",
            )
    elif case == "dead_host":
        _kill(domain)

    response = _post(client, route, token, origin)

    assert response.status_code == 401


@pytest.mark.parametrize("route", ["oidc_confirm_describe", "oidc_confirm"])
@pytest.mark.parametrize("case", ["expired", "wrong_type", "replayed"])
def test_confirm_failures_share_one_body(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, route: str, case: str
) -> None:
    """Every token failure answers the same 401 body, so a caller cannot tell the causes apart."""
    token = _pending(client, sso_user)
    if case == "expired":
        with patch("accounts.jwt.OIDC_CONFIRM_TOKEN_LIFETIME", timedelta(seconds=-1)):
            token = create_oidc_confirm_tenant_token(
                user_id=str(sso_user.pk),
                return_url="/",
                tenant_host=HOST,
                binding=oidc_service._binding(client.cookies["oidc_confirm"].value),
                jti="e2",
            )
    elif case == "wrong_type":
        token = create_oidc_login_token(user_id=str(sso_user.pk), return_url="/", jti="p2")
    else:
        cookie = client.cookies["oidc_confirm"].value
        assert _post(client, "oidc_confirm", token).status_code == 200  # burns the token
        client.cookies["oidc_confirm"] = cookie  # keep the cookie check passing: only the blacklist refuses

    response = _post(client, route, token)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid login token."}


def test_confirm_race_loser_gets_the_same_body(client: Client, domain: OrganizationDomain, sso_user: RevelUser) -> None:
    """The loser of two concurrent confirms passes every check, then loses the single-use claim."""
    token = _pending(client, sso_user)
    with patch.object(oidc_service, "consume_one_shot_token", side_effect=HttpError(401, "Token is blacklisted.")):
        response = _post(client, "oidc_confirm", token)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid login token."}


@pytest.mark.parametrize("route", ["oidc_confirm_describe", "oidc_confirm"])
@pytest.mark.parametrize("case", ["banned_inactive", "staff", "credentials_changed"])
def test_confirm_refuses_changed_user(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, route: str, case: str
) -> None:
    token = _pending(client, sso_user)
    if case == "banned_inactive":
        RevelUser.objects.filter(pk=sso_user.pk).update(is_active=False)
    elif case == "staff":
        RevelUser.objects.filter(pk=sso_user.pk).update(is_staff=True)
    else:
        RevelUser.objects.filter(pk=sso_user.pk).update(credentials_changed_at=timezone.now() + timedelta(minutes=1))

    assert _post(client, route, token).status_code == 401


def test_confirm_returns_tenant_redirect_with_tenant_token_and_clears_cookie(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    response = _post(client, "oidc_confirm", _pending(client, sso_user))

    assert response.status_code == 200
    url = urlparse(response.json()["redirect_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{TENANT_ORIGIN}/auth/callback"
    token = parse_qs(url.query)["token"][0]
    payload = validate_oidc_exchange_token(token)
    assert isinstance(payload, OIDCLoginTenantPayload)
    assert payload.tenant_host == HOST
    assert response.cookies["oidc_confirm"]["max-age"] == 0


def test_confirm_redirect_uses_the_custom_domain_url_template(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, settings: t.Any
) -> None:
    settings.CUSTOM_DOMAIN_URL_TEMPLATE = "http://{hostname}:5173"

    response = _post(client, "oidc_confirm", _pending(client, sso_user))

    assert response.status_code == 200
    assert response.json()["redirect_url"].startswith(f"http://{HOST}:5173/auth/callback?token=")


def test_confirm_replay_is_refused(client: Client, domain: OrganizationDomain, sso_user: RevelUser) -> None:
    token = _pending(client, sso_user)
    assert _post(client, "oidc_confirm", token).status_code == 200

    assert _post(client, "oidc_confirm", token).status_code == 401
    assert _post(client, "oidc_confirm_describe", token).status_code == 401


def test_failed_confirm_burns_token_but_origin_mismatch_does_not(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    token = _pending(client, sso_user)
    assert _post(client, "oidc_confirm", token, TENANT_ORIGIN).status_code == 401
    assert _post(client, "oidc_confirm_describe", token).status_code == 200  # not burned by the Origin mismatch

    RevelUser.objects.filter(pk=sso_user.pk).update(is_staff=True)
    assert _post(client, "oidc_confirm", token).status_code == 401
    assert BlacklistedToken.objects.count() == 1  # burned by the user check


# --- exchange --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("origin", [None, PLATFORM, OTHER_ORIGIN])
def test_exchange_binds_to_token_host_whatever_the_origin(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, origin: str | None
) -> None:
    token = _confirm_token(client, sso_user)

    response = _exchange(client, token, origin)

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["return_url"] == "/events/1"
    for payload in (RefreshToken(body["refresh"]).payload, AccessToken(body["access"]).payload):
        assert payload["tenant_host"] == HOST
        assert isinstance(payload["tenant_session_iat"], int)


def test_exchange_session_dates_from_the_hand_off_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    token = create_oidc_login_tenant_token(
        user_id=str(sso_user.pk),
        return_url="/",
        jti="h1",
        tenant_host=HOST,
        tenant_session_iat=int(timezone.now().timestamp()) - 30,
    )
    iat = oidc_service.validate_oidc_exchange_token(token).tenant_session_iat  # type: ignore[attr-defined]

    body = _exchange(client, token).json()

    assert RefreshToken(body["refresh"]).payload["tenant_session_iat"] == iat


def test_exchange_rejects_pending_token(client: Client, domain: OrganizationDomain, sso_user: RevelUser) -> None:
    assert _exchange(client, _pending(client, sso_user)).status_code == 401


def test_exchange_replay_is_refused(client: Client, domain: OrganizationDomain, sso_user: RevelUser) -> None:
    token = _confirm_token(client, sso_user)
    assert _exchange(client, token).status_code == 200
    assert _exchange(client, token).status_code == 401


@pytest.mark.parametrize("case", ["domain_killed", "reverified", "staff", "stale"])
def test_exchange_refuses_and_burns_when_host_or_user_changed(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, case: str
) -> None:
    token = _confirm_token(client, sso_user)
    if case == "domain_killed":
        _kill(domain)
    elif case == "reverified":
        OrganizationDomain.objects.filter(pk=domain.pk).update(verified_at=timezone.now() + timedelta(minutes=5))
    elif case == "staff":
        RevelUser.objects.filter(pk=sso_user.pk).update(is_superuser=True)
    else:
        RevelUser.objects.filter(pk=sso_user.pk).update(credentials_changed_at=timezone.now() + timedelta(minutes=5))

    assert _exchange(client, token).status_code == 401
    assert BlacklistedToken.objects.filter(token__token=token).exists()


def test_platform_validator_rejects_tenant_token() -> None:
    token = create_oidc_login_tenant_token(
        user_id="6f0ee7d4-5d3a-4b8e-8f3c-0a5a7d3f9c11", return_url="/", jti="t1", tenant_host=HOST, tenant_session_iat=1
    )
    with pytest.raises(AuthenticationFailed):
        validate_oidc_login_token(token)


def test_otp_validator_rejects_oidc_tokens() -> None:
    token = create_oidc_login_tenant_token(
        user_id="6f0ee7d4-5d3a-4b8e-8f3c-0a5a7d3f9c11", return_url="/", jti="t1", tenant_host=HOST, tenant_session_iat=1
    )
    with pytest.raises(AuthenticationFailed):
        validate_otp_jwt(token)


# --- 2FA -------------------------------------------------------------------------------------------------------


@pytest.fixture
def totp_sso_user(sso_user: RevelUser) -> RevelUser:
    RevelUser.objects.filter(pk=sso_user.pk).update(totp_active=True)
    sso_user.refresh_from_db()
    assert sso_user.totp_active
    return sso_user


def _otp(client: Client, user: RevelUser, temp: str, origin: str | None) -> t.Any:
    headers = {"Origin": origin} if origin else {}
    return client.post(
        reverse("api:token_obtain_pair_otp"),
        data=json.dumps({"token": temp, "otp": pyotp.TOTP(user.totp_secret).now()}),
        content_type="application/json",
        headers=headers,
    )


def test_exchange_with_2fa_returns_tenant_temp_token(
    client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser
) -> None:
    response = _exchange(client, _confirm_token(client, totp_sso_user))

    body = response.json()
    assert body["type"] == "otp"
    payload = validate_otp_jwt(body["token"])
    assert payload.type == "totp-access-tenant"
    assert payload.tenant_host == HOST


@pytest.mark.parametrize("origin", [None, PLATFORM, OTHER_ORIGIN])
def test_otp_step_binds_to_temp_token_host_whatever_the_origin(
    client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser, origin: str | None
) -> None:
    temp = _exchange(client, _confirm_token(client, totp_sso_user)).json()["token"]

    response = _otp(client, totp_sso_user, temp, origin)

    assert response.status_code == 200, response.content
    assert RefreshToken(response.json()["refresh"]).payload["tenant_host"] == HOST


def test_otp_step_refuses_dead_host(client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser) -> None:
    temp = _exchange(client, _confirm_token(client, totp_sso_user)).json()["token"]
    _kill(domain)

    assert _otp(client, totp_sso_user, temp, PLATFORM).status_code == 401


def test_otp_step_refuses_staff(client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser) -> None:
    temp = _exchange(client, _confirm_token(client, totp_sso_user)).json()["token"]
    RevelUser.objects.filter(pk=totp_sso_user.pk).update(is_staff=True)

    assert _otp(client, totp_sso_user, temp, PLATFORM).status_code == 401


def test_platform_temp_token_keeps_origin_behaviour(
    client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser
) -> None:
    temp = auth_service.get_temporary_otp_jwt(totp_sso_user)

    body = _otp(client, totp_sso_user, temp, TENANT_ORIGIN).json()

    assert RefreshToken(body["refresh"]).payload["tenant_host"] == HOST
    assert validate_otp_jwt(temp).type == "totp-access"


# --- exchange binding (#1897) ----------------------------------------------------------------------------------

SECRET = "browser-secret-1"  # noqa: S105 - a test value
OTHER_SECRET = "browser-secret-2"  # noqa: S105 - a test value
BINDING_HASH = oidc_service._binding(SECRET)


def test_tenant_flow_carries_the_binding_to_the_hand_off_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    token = _confirm_token(client, sso_user, BINDING_HASH)

    payload = validate_oidc_exchange_token(token)
    assert isinstance(payload, OIDCLoginTenantPayload)
    assert payload.exchange_binding == BINDING_HASH
    assert _exchange(client, token, binding=SECRET).status_code == 200


@pytest.mark.parametrize("binding", [None, OTHER_SECRET, "", "é"])
def test_tenant_exchange_refusal_burns_the_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, binding: str | None
) -> None:
    token = _confirm_token(client, sso_user, BINDING_HASH)

    refused = _exchange(client, token, binding=binding)

    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid login token."
    assert BlacklistedToken.objects.filter(token__jti=validate_oidc_exchange_token(token).jti).exists()
    assert _exchange(client, token, binding=SECRET).status_code == 401  # a refused hand-off is dead


def test_pending_token_carries_the_binding(client: Client, domain: OrganizationDomain, sso_user: RevelUser) -> None:
    from accounts.jwt import validate_oidc_confirm_tenant_token

    pending = _pending(client, sso_user, BINDING_HASH)

    assert validate_oidc_confirm_tenant_token(pending).exchange_binding == BINDING_HASH


def test_tenant_binding_flag_off_accepts_unbound_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    token = _confirm_token(client, sso_user)

    assert _exchange(client, token, binding=OTHER_SECRET).status_code == 200


def test_tenant_binding_flag_on_refuses_unbound_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, settings: t.Any
) -> None:
    settings.OIDC_EXCHANGE_REQUIRE_BINDING = True
    token = _confirm_token(client, sso_user)

    refused = _exchange(client, token, binding=SECRET)

    assert refused.status_code == 401
    assert refused.json()["detail"] == "Invalid login token."
    assert BlacklistedToken.objects.filter(token__jti=validate_oidc_exchange_token(token).jti).exists()


def test_tenant_binding_flag_on_accepts_bound_token(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser, settings: t.Any
) -> None:
    settings.OIDC_EXCHANGE_REQUIRE_BINDING = True

    assert _exchange(client, _confirm_token(client, sso_user, BINDING_HASH), binding=SECRET).status_code == 200


def test_binding_is_enforced_before_the_otp_challenge(
    client: Client, domain: OrganizationDomain, totp_sso_user: RevelUser
) -> None:
    token = _confirm_token(client, totp_sso_user, BINDING_HASH)

    refused = _exchange(client, token, binding=OTHER_SECRET)

    assert refused.status_code == 401
    assert "token" not in refused.json()
    answered = _exchange(client, _confirm_token(client, totp_sso_user, BINDING_HASH), binding=SECRET)
    assert answered.status_code == 200
    assert answered.json()["type"] == "otp"


# --- login error destination (return host) ---------------------------------------------------------------------


def test_start_failure_with_active_host_lands_on_tenant_login(client: Client, domain: OrganizationDomain) -> None:
    response = _start(client, binding_hash="NOT-A-HASH")

    assert response.status_code == 302
    assert response["Location"] == f"{TENANT_ORIGIN}/login?error=oidc_state"
    assert response.cookies["oidc_state"]["max-age"] == 0
    assert response.cookies["oidc_return_host"]["max-age"] == 0


def test_start_failure_with_inactive_host_lands_on_platform_login(client: Client, org: Organization) -> None:
    response = _start(client, host="unknown.example.org", binding_hash="NOT-A-HASH")

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_state"


def test_start_sets_the_return_host_cookie_only_for_an_active_host(client: Client, domain: OrganizationDomain) -> None:
    cookie = _start(client).cookies["oidc_return_host"]
    assert cookie.value == HOST
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/api/auth/oidc"
    assert int(cookie["max-age"]) == oidc_service.STATE_TTL_SECONDS
    assert _start(client, host=None).cookies["oidc_return_host"]["max-age"] == 0  # a platform start clears it
    assert _start(client, host="unknown.example.org").cookies["oidc_return_host"]["max-age"] == 0


def _denied_callback(client: Client, state: str | None = None) -> t.Any:
    """The IdP's error redirect. It echoes the ``state`` of the attempt (the one in the cookie by default)."""
    cookie = client.cookies.get("oidc_state")
    params = {"error": "access_denied", "state": state if state is not None else (cookie.value if cookie else "")}
    return client.get(reverse("api:oidc_callback", kwargs={"provider": "google"}), params)


def test_callback_failure_of_another_attempt_lands_on_platform_login(
    client: Client, domain: OrganizationDomain
) -> None:
    """The return-host cookie belongs to the latest start: a callback with another state does not use it."""
    _start(client)

    response = _denied_callback(client, state="state-of-an-older-attempt")

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_denied"
    assert response.cookies["oidc_return_host"]["max-age"] == 0


def test_callback_failure_with_active_host_cookie_lands_on_tenant_login(
    client: Client, domain: OrganizationDomain
) -> None:
    _start(client)

    response = _denied_callback(client)

    assert response["Location"] == f"{TENANT_ORIGIN}/login?error=oidc_denied"
    assert response.cookies["oidc_state"]["max-age"] == 0
    assert response.cookies["oidc_return_host"]["max-age"] == 0


def test_callback_failure_with_inactive_host_cookie_lands_on_platform_login(
    client: Client, domain: OrganizationDomain
) -> None:
    _start(client)
    _kill(domain)

    response = _denied_callback(client)

    assert response["Location"] == f"{PLATFORM}/login?error=oidc_denied"
    assert response.cookies["oidc_return_host"]["max-age"] == 0


def test_callback_failure_without_cookie_lands_on_platform_login(client: Client, domain: OrganizationDomain) -> None:
    assert _denied_callback(client)["Location"] == f"{PLATFORM}/login?error=oidc_denied"


def test_callback_success_clears_the_return_host_cookie(
    client: Client, domain: OrganizationDomain, sso_user: RevelUser
) -> None:
    response = _callback(client, _state_of(_start(client)), sso_user)

    assert response.cookies["oidc_return_host"]["max-age"] == 0
