"""Generic OpenID Connect relying-party flow.

Backend-handled authorization-code + PKCE login against any provider in
``settings.OIDC_PROVIDERS``. See docs/superpowers/specs/2026-09-02-oidc-relying-party-design.md
and ADR-0016.
"""

import base64
import hashlib
import re
import secrets
import time
import typing as t
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

import httpx
import jwt
import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra.exceptions import AuthenticationFailed
from ninja_jwt.schema import TokenObtainPairOutputSchema
from pydantic import BaseModel, EmailStr, Field, ValidationError

from accounts import schema
from accounts.exceptions import OIDCLoginError
from accounts.jwt import (
    OIDCConfirmTenantPayload,
    OIDCLoginTenantPayload,
    check_blacklist,
    consume_one_shot_token,
    create_oidc_confirm_tenant_token,
    create_oidc_login_tenant_token,
    create_oidc_login_token,
    validate_oidc_confirm_tenant_token,
    validate_oidc_exchange_token,
)
from accounts.jwt import blacklist as blacklist_token
from accounts.models import ExternalIdentity, RevelUser
from accounts.service import account as account_service
from accounts.service import tenant_session
from common.exception_logging import error_summary
from common.models import SiteSettings
from common.safe_http import BlockedTargetError, SafeHTTPError, safe_request
from common.service.upload_service import safe_save_uploaded_file
from common.utils import get_or_create_with_race_protection
from events.service import tenant_service
from events.utils.frontend_urls import frontend_base_url_for_domain
from revel.oidc_config import OIDCProviderConfig

logger = structlog.get_logger(__name__)

STATE_TTL_SECONDS = 600
DISCOVERY_TTL_SECONDS = 24 * 3600
HTTP_TIMEOUT_SECONDS = 10.0
ALLOWED_ID_TOKEN_ALGS = ["RS256", "ES256"]
#: Binds the ``state`` to the browser between ``/start`` and ``/callback`` (login-CSRF guard).
OIDC_STATE_COOKIE = "oidc_state"
OIDC_STATE_COOKIE_PATH = "/api/auth/oidc"
#: Binds the pending token of a tenant sign-in to the browser between the callback and the platform confirm step.
OIDC_CONFIRM_COOKIE = "oidc_confirm"
OIDC_CONFIRM_COOKIE_MAX_AGE = 300
#: The validated tenant host a sign-in started from, so a failure can return the browser to that host's login page.
OIDC_RETURN_HOST_COOKIE = "oidc_return_host"
_BINDING_HASH_RE = re.compile(r"[0-9a-f]{64}")
_INVALID_LOGIN_TOKEN = "Invalid login token."  # noqa: S105 - an error message, not a credential
PICTURE_MAX_BYTES = 5 * 1024 * 1024
_PICTURE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_GOOGLE_PICTURE_SIZE_RE = re.compile(r"=s\d+-c$")


def frontend_base_url() -> str:
    """The frontend origin from the runtime ``SiteSettings`` (the same source every other frontend link uses)."""
    return str(SiteSettings.get_solo().frontend_base_url).rstrip("/")


def get_provider(key: str) -> OIDCProviderConfig:
    """Return the configured provider for ``key``.

    Raises:
        OIDCLoginError("provider"): Unknown key (a stale link, or a provider the operator
            removed). Not a 404: the caller is a browser navigation, so it must land on the
            login page.
    """
    for provider in settings.OIDC_PROVIDERS:
        if provider.key == key:
            return provider
    logger.warning("oidc_unknown_provider", provider=key)
    raise OIDCLoginError("provider")


def safe_return_url(url: str | None) -> str:
    """Accept only a relative path (``/...``), never a scheme or host. Defaults to ``/``.

    Host/scheme rejection (including control-character smuggling via a tab, CR, or LF right
    after the leading slash, which ``urlsplit`` would otherwise resolve to an external host)
    is delegated to Django's own :func:`~django.utils.http.url_has_allowed_host_and_scheme`.
    """
    if (
        not url
        or len(url) > 2048
        or not url.startswith("/")
        or url.startswith("//")
        or url.startswith("/\\")
        or not url_has_allowed_host_and_scheme(url, allowed_hosts=None)
    ):
        return "/"
    return url


def _http_client() -> httpx.Client:
    """Factory for the outbound HTTP client (monkeypatched in tests)."""
    return httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False)


def _state_key(state: str) -> str:
    return f"oidc:state:{state}"


def _discovery_key(provider: OIDCProviderConfig) -> str:
    # Keyed on the issuer too, so changing ``OIDC_<KEY>_ISSUER`` for an existing key does not
    # keep serving the old issuer's endpoints (and posting the client secret there) for a day.
    return f"oidc:discovery:{provider.key}:{provider.issuer}"


class DiscoveryDocument(BaseModel):
    """The subset of the OpenID configuration document Revel uses."""

    issuer: str = Field(min_length=1)
    authorization_endpoint: str = Field(min_length=1)
    token_endpoint: str = Field(min_length=1)
    jwks_uri: str = Field(min_length=1)


def discovery(provider: OIDCProviderConfig) -> DiscoveryDocument:
    """Fetch (and cache for a day) the provider's OpenID configuration document.

    Raises:
        OIDCLoginError("provider"): On transport failure, non-2xx, a malformed document,
            an issuer mismatch, or a non-https endpoint outside ``DEBUG``.
    """
    cached = cache.get(_discovery_key(provider))
    if cached is not None:
        return DiscoveryDocument.model_validate(cached)
    url = f"{provider.issuer}/.well-known/openid-configuration"
    try:
        with _http_client() as client:
            response = client.get(url)
            response.raise_for_status()
            doc = DiscoveryDocument.model_validate(response.json())
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:  # pydantic's ValidationError is a ValueError
        logger.warning("oidc_discovery_failed", provider=provider.key, error=error_summary(e))
        raise OIDCLoginError("provider") from e
    if doc.issuer.rstrip("/") != provider.issuer:
        logger.warning("oidc_discovery_issuer_mismatch", provider=provider.key, issuer=doc.issuer)
        raise OIDCLoginError("provider")
    for endpoint in (doc.authorization_endpoint, doc.token_endpoint, doc.jwks_uri):
        # The client secret, code and PKCE verifier are posted to token_endpoint; never in cleartext.
        if not endpoint.startswith("https://") and not settings.DEBUG:
            logger.warning("oidc_discovery_insecure_endpoint", provider=provider.key, endpoint=endpoint)
            raise OIDCLoginError("provider")
    cache.set(_discovery_key(provider), doc.model_dump(), DISCOVERY_TTL_SECONDS)
    return doc


def _redirect_uri(provider: OIDCProviderConfig) -> str:
    return f"{settings.BASE_URL.rstrip('/')}/api/auth/oidc/{provider.key}/callback"


@dataclass(frozen=True)
class OIDCLoginStart:
    """The IdP authorization URL, and the state the controller binds to the browser via a cookie."""

    url: str
    state: str


class _StateEntry(t.TypedDict):
    """What ``begin_login`` stores in the cache under the ``state``, for ``complete_login`` to consume."""

    provider: str
    nonce: str
    verifier: str
    return_url: str
    # Absent in platform flows and in entries stored by an older release. An older release's callback ignores it and
    # completes a plain platform login in the same browser: no token reaches the tenant host.
    tenant_host: t.NotRequired[str]
    # SHA-256 hex of the secret the starting browser's frontend holds; copied into the hand-off token (#1897).
    exchange_binding: t.NotRequired[str]


#: Failure codes about the flow, not the account: only these may go back to a custom domain, whose DNS the
#: organization controls. Codes that describe the account (banned, inactive, staff, ...) stay on the platform.
_TENANT_SAFE_ERROR_CODES = frozenset({"denied", "provider", "state"})


def login_error_url(code: str, return_host: str | None) -> str:
    """The login page a failed sign-in lands on.

    The active tenant host it started from for a flow-level failure, else the platform login page.
    """
    host = tenant_service.active_tenant_host(return_host) if code in _TENANT_SAFE_ERROR_CODES else None
    base = frontend_base_url_for_domain(host, True) if host else frontend_base_url()
    return f"{base}/login?error=oidc_{code}"


def begin_login(
    provider: OIDCProviderConfig,
    return_url: str | None,
    *,
    tenant_host: str | None = None,
    binding_hash: str | None = None,
) -> OIDCLoginStart:
    """Start a login: store state/nonce/PKCE in the cache and return the IdP authorization URL.

    Args:
        provider: The configured provider.
        return_url: Relative path to land on after the sign-in.
        tenant_host: A validated active tenant host (see ``tenant_service.active_tenant_host``) when the
            sign-in started on a custom domain. Kept server-side in the state entry. The IdP is asked to
            show its account chooser, so a session at the IdP is never reused silently.
        binding_hash: SHA-256 hex of a secret the starting browser's frontend keeps. It is stored in the state
            entry and ends up in the hand-off token, which ``redeem_login_token`` then checks. Never logged.

    Raises:
        OIDCLoginError("state"): ``binding_hash`` is not 64 lowercase hex characters.
    """
    if binding_hash is not None and not _BINDING_HASH_RE.fullmatch(binding_hash):
        raise OIDCLoginError("state")
    # Resolve discovery before writing any state, so a provider failure leaves nothing behind.
    authorization_endpoint = discovery(provider).authorization_endpoint
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    entry: _StateEntry = {
        "provider": provider.key,
        "nonce": nonce,
        "verifier": verifier,
        "return_url": safe_return_url(return_url),
    }
    if tenant_host is not None:
        entry["tenant_host"] = tenant_host
    if binding_hash is not None:
        entry["exchange_binding"] = binding_hash
    cache.set(_state_key(state), entry, STATE_TTL_SECONDS)
    params = {
        "response_type": "code",
        "client_id": provider.client_id,
        "redirect_uri": _redirect_uri(provider),
        "scope": provider.scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if tenant_host is not None:
        params["prompt"] = "select_account"
    logger.info("oidc_login_started", provider=provider.key, tenant_host=tenant_host)
    return OIDCLoginStart(url=f"{authorization_endpoint}?{urlencode(params)}", state=state)


def state_matches_cookie(cookie_value: str | None, state: str) -> bool:
    """Whether the ``state`` returned by the IdP matches the value bound to the browser via cookie.

    Guards against login CSRF: without this, an attacker could complete their own IdP
    login and trick a victim's browser into loading the resulting callback URL, logging
    the victim into the attacker's account.
    """
    # compare_digest raises TypeError on non-ASCII str; ``state`` is untrusted query input.
    return cookie_value is not None and state.isascii() and secrets.compare_digest(cookie_value, state)


class OIDCClaims(BaseModel):
    """The subset of ID-token claims Revel uses."""

    sub: str
    email: EmailStr | None = None
    email_verified: bool = False
    given_name: str = ""
    family_name: str = ""
    locale: str | None = None
    picture: str | None = None


_jwk_clients: dict[tuple[str, str], jwt.PyJWKClient] = {}


def _signing_key(provider: OIDCProviderConfig, id_token: str) -> t.Any:
    """Resolve the ID token's signing key from the provider's JWKS (cached per process).

    Cached by ``(provider.key, jwks_uri)`` so a JWKS URI change (once ``discovery()``'s cache
    expires and re-fetches a new one) rebuilds the client instead of pinning the old endpoint
    forever. Monkeypatched in tests to return a local public key.
    """
    jwks_uri = discovery(provider).jwks_uri
    cache_key = (provider.key, jwks_uri)
    client = _jwk_clients.get(cache_key)
    if client is None:
        client = jwt.PyJWKClient(jwks_uri, cache_keys=True, lifespan=3600)
        _jwk_clients[cache_key] = client
    return client.get_signing_key_from_jwt(id_token).key


def _pop_state(provider: OIDCProviderConfig, state: str) -> _StateEntry:
    """Consume the state entry created by :func:`begin_login`. Single use.

    ``cache.delete`` reports whether the key existed, so of two concurrent callbacks with the
    same ``state`` only the one whose delete wins gets the entry.
    """
    key = _state_key(state)
    entry = cache.get(key)
    consumed = cache.delete(key)
    if not entry or not consumed or entry.get("provider") != provider.key:
        logger.warning("oidc_state_invalid", provider=provider.key)
        raise OIDCLoginError("state")
    return t.cast(_StateEntry, entry)


def _exchange_code(provider: OIDCProviderConfig, code: str, verifier: str) -> str:
    """Redeem the authorization code at the token endpoint and return the raw ``id_token``."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _redirect_uri(provider),
        "client_id": provider.client_id,
        "client_secret": provider.client_secret,
        "code_verifier": verifier,
    }
    headers: dict[str, str] = {}
    if provider.token_auth == "client_secret_basic":
        # RFC 6749 §2.3.1: form-urlencode id and secret before Basic-encoding; never send both forms.
        credentials = f"{quote(provider.client_id, safe='')}:{quote(provider.client_secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
        del data["client_secret"]
    try:
        with _http_client() as client:
            response = client.post(discovery(provider).token_endpoint, data=data, headers=headers)
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        logger.warning("oidc_token_exchange_failed", provider=provider.key, error=error_summary(e))
        raise OIDCLoginError("provider") from e
    if not isinstance(body, dict):
        logger.warning("oidc_token_response_not_an_object", provider=provider.key)
        raise OIDCLoginError("provider")
    id_token = body.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        logger.warning("oidc_token_response_missing_id_token", provider=provider.key)
        raise OIDCLoginError("provider")
    return id_token


def _verify_id_token(provider: OIDCProviderConfig, id_token: str, nonce: str) -> OIDCClaims:
    """Verify signature, issuer, audience, expiry and nonce; return the parsed claims."""
    try:
        payload = jwt.decode(
            id_token,
            key=_signing_key(provider, id_token),
            algorithms=ALLOWED_ID_TOKEN_ALGS,
            audience=provider.client_id,
            issuer=discovery(provider).issuer,
            options={"require": ["exp", "iat", "sub"]},
            leeway=30,  # Google intermittently issues tokens with `iat` a few seconds ahead of our clock.
        )
    except jwt.PyJWTError as e:
        logger.warning("oidc_id_token_invalid", provider=provider.key, error=error_summary(e))
        raise OIDCLoginError("provider") from e
    if payload.get("nonce") != nonce:
        logger.warning("oidc_nonce_mismatch", provider=provider.key)
        raise OIDCLoginError("state")
    if "azp" in payload and payload["azp"] != provider.client_id:
        logger.warning("oidc_azp_mismatch", provider=provider.key)
        raise OIDCLoginError("provider")
    try:
        return OIDCClaims.model_validate(payload)
    except ValidationError as e:
        logger.warning("oidc_id_token_claims_invalid", provider=provider.key)
        raise OIDCLoginError("provider") from e


def _language_from_locale(locale: str | None) -> str:
    """Map an IdP locale like ``de-AT`` to a supported language code, else the site default."""
    if not locale:
        return str(settings.LANGUAGE_CODE)
    lang = locale.split("-")[0].lower()
    return lang if lang in {code for code, _ in settings.LANGUAGES} else str(settings.LANGUAGE_CODE)


def _adopt_unverified_account(user: RevelUser) -> None:
    """Mark an unverified account verified and drop every credential set before this login.

    Nothing proved the address belonged to whoever set those credentials, so the IdP's
    assertion is the first proof of ownership. The account starts over like an OIDC-created one:
    no usable password, no 2FA enrollment, no live sessions or linked Telegram account, and
    ``credentials_changed_at`` voids any pending email-change link and earlier access tokens. An
    account somebody signed up for again meanwhile also loses its profile and referral.
    """
    account_service.adopt_unverified_account(user, password=None)
    logger.info("oidc_unverified_account_adopted", user_id=str(user.id))


def _refuse_staff_on_tenant(provider: OIDCProviderConfig, user: RevelUser) -> None:
    """Staff and superusers sign in on the main site only; never through a custom domain."""
    if user.is_staff or user.is_superuser:
        logger.warning("oidc_tenant_login_staff_refused", provider=provider.key, user_id=str(user.id))
        raise OIDCLoginError("staff_tenant")


@transaction.atomic
def _resolve_user(  # noqa: C901
    provider: OIDCProviderConfig, claims: OIDCClaims, *, refuse_staff: bool = False
) -> RevelUser:
    """Find the user for verified claims, linking or creating as needed.

    ``refuse_staff`` (a sign-in started on a custom domain) refuses a staff or superuser account with
    ``OIDCLoginError("staff_tenant")`` before anything is written, so the refusal leaves the account unchanged.

    Order: existing identity → existing account by email (link) → new account. The last two
    both require the IdP to assert ``email_verified``: an unverified address must neither
    take over an existing account nor mint a new one Revel would treat as verified.
    ``is_staff``/``is_superuser`` are never derived from claims.
    """
    from accounts.service.global_ban_service import is_email_globally_banned

    identity = ExternalIdentity.objects.select_related("user").filter(provider=provider.key, subject=claims.sub).first()
    if identity is not None:
        identity_user = identity.user
        if is_email_globally_banned(identity_user.email):
            raise OIDCLoginError("banned")
        if not identity_user.is_active:
            raise OIDCLoginError("inactive")
        if refuse_staff:
            _refuse_staff_on_tenant(provider, identity_user)
        logger.info(
            "oidc_login_completed", provider=provider.key, user_id=str(identity_user.id), created=False, linked=False
        )
        return identity_user

    if not claims.email:
        raise OIDCLoginError("no_email")
    if not claims.email_verified:
        logger.warning("oidc_login_refused_unverified_email", provider=provider.key)
        raise OIDCLoginError("unverified_email")
    email = str(claims.email).lower()
    if is_email_globally_banned(email):
        raise OIDCLoginError("banned")

    user = RevelUser.objects.select_for_update().filter(username__iexact=email).first()
    created = False
    if user is None:
        user, created = get_or_create_with_race_protection(
            RevelUser,
            Q(username__iexact=email),
            {
                "username": email,
                "email": email,
                "first_name": claims.given_name,
                "last_name": claims.family_name,
                "email_verified": True,
                "guest": False,
                "is_active": True,
                "language": _language_from_locale(claims.locale),
            },
        )
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
            if claims.picture:
                from accounts.tasks.profile_picture import fetch_oidc_profile_picture

                user_id, picture_url = str(user.id), claims.picture
                transaction.on_commit(lambda: fetch_oidc_profile_picture.delay(user_id=user_id, url=picture_url))
    if not created:
        # Existing account — also reached when a concurrent request won the create race above,
        # so that user still goes through the same checks and upgrades.
        if not user.is_active and not user.guest:
            raise OIDCLoginError("inactive")
        if refuse_staff:
            _refuse_staff_on_tenant(provider, user)  # before any write below
        if user.guest:
            account_service.convert_guest(user, reactivate=True)
            if not user.is_active:  # lost a race with a deactivation: values were copied back
                raise OIDCLoginError("inactive")
        elif not user.email_verified:
            _adopt_unverified_account(user)

    # An IdP that re-issued ``sub`` for this verified email (account recreated there) replaces
    # the stale row instead of accumulating one identity per sub. Safe under the user row lock
    # taken above; the (user, provider) constraint makes the invariant explicit.
    rotated, _ = user.external_identities.filter(provider=provider.key).exclude(subject=claims.sub).delete()
    if rotated:
        logger.info("oidc_identity_subject_rotated", provider=provider.key, user_id=str(user.id))
    identity, _identity_created = get_or_create_with_race_protection(
        ExternalIdentity,
        Q(provider=provider.key, subject=claims.sub),
        {"user": user, "provider": provider.key, "subject": claims.sub, "email": email},
    )
    if rotated or _identity_created:
        user.identities_changed_at = timezone.now()
        user.save(update_fields=["identities_changed_at"])
    logger.info("oidc_login_completed", provider=provider.key, user_id=str(user.id), created=created, linked=True)
    return user


@dataclass(frozen=True)
class TenantLoginPending:
    """Result of a tenant sign-in callback: the pending token and the secret that goes in the cookie."""

    token: str
    binding_secret: str


def _binding(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def complete_login(provider: OIDCProviderConfig, code: str, state: str) -> str | TenantLoginPending:
    """Finish the callback: consume state, exchange the code, verify claims, resolve the user.

    Returns:
        The one-time login token to hand to the frontend (platform flow), or a :class:`TenantLoginPending`
        when the sign-in started on a custom domain: the browser must first confirm it on the platform.

    Raises:
        OIDCLoginError: For every expected failure (mapped to a login-page redirect).
    """
    entry = _pop_state(provider, state)
    tenant_host = entry.get("tenant_host")
    if tenant_host is not None and tenant_service.active_tenant_host(tenant_host) is None:
        # The domain died between start and callback: no code exchange, no account created or linked.
        logger.warning("oidc_tenant_host_dead_at_callback", provider=provider.key)
        raise OIDCLoginError("state")
    id_token = _exchange_code(provider, code, entry["verifier"])
    claims = _verify_id_token(provider, id_token, entry["nonce"])
    user = _resolve_user(provider, claims, refuse_staff=tenant_host is not None)
    exchange_binding = entry.get("exchange_binding")
    if tenant_host is None:
        return create_oidc_login_token(
            user_id=str(user.id), return_url=entry["return_url"], jti=uuid4().hex, exchange_binding=exchange_binding
        )
    secret = secrets.token_urlsafe(32)
    token = create_oidc_confirm_tenant_token(
        user_id=str(user.id),
        return_url=entry["return_url"],
        tenant_host=tenant_host,
        binding=_binding(secret),
        jti=uuid4().hex,
        exchange_binding=exchange_binding,
    )
    return TenantLoginPending(token=token, binding_secret=secret)


def _platform_origin() -> str:
    parts = urlsplit(frontend_base_url())
    return f"{parts.scheme}://{parts.netloc}"


def _credentials_stale(user: RevelUser, issued_at: t.Any) -> bool:
    """Whether a credential change came after ``issued_at`` (whole seconds, as in ``common.auth_base``)."""
    return bool(
        user.credentials_changed_at and int(issued_at.timestamp()) < int(user.credentials_changed_at.timestamp())
    )


def _load_pending(
    token: str, cookie_value: str | None, origin: str | None, *, burn: bool
) -> tuple[OIDCConfirmTenantPayload, RevelUser]:
    """Run every check the platform confirm page needs on a pending tenant sign-in token.

    The request must come from the platform frontend (``Origin``, exact match) and from the browser that
    did the callback (cookie matches the token's binding). The token must be valid, not used, and its host
    must still be active. The user must still be allowed in and not staff.

    Args:
        token: The pending token.
        cookie_value: The ``oidc_confirm`` cookie, if any.
        origin: The request ``Origin`` header, if any.
        burn: Blacklist the token when it parsed but a later check fails (not for ``Origin`` or cookie
            mismatches: anyone holding the URL could otherwise kill the sign-in).

    Raises:
        AuthenticationFailed: 401 for any failure. One message for all, so a caller learns nothing.
    """
    from accounts.service.global_ban_service import is_email_globally_banned

    if origin != _platform_origin():
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    try:
        payload = validate_oidc_confirm_tenant_token(token)
    except AuthenticationFailed:
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN) from None
    if not (
        cookie_value is not None
        and cookie_value.isascii()
        and secrets.compare_digest(_binding(cookie_value), payload.binding)
    ):
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    try:
        check_blacklist(payload.jti)
    except HttpError:
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN) from None
    user = RevelUser.objects.filter(id=payload.user_id, is_active=True).first()
    if (
        user is None
        or tenant_service.active_tenant_host(payload.tenant_host) != payload.tenant_host
        or _credentials_stale(user, payload.iat)
        or is_email_globally_banned(user.email)
        or user.is_staff
        or user.is_superuser
    ):
        if burn:
            blacklist_token(token)
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    return payload, user


def describe_pending_login(
    token: str, cookie_value: str | None, origin: str | None
) -> schema.OIDCConfirmDescriptionSchema:
    """What the platform confirm page shows: host, organization name and account email. Does not consume the token."""
    payload, user = _load_pending(token, cookie_value, origin, burn=False)
    organization = tenant_service.get_tenant_organization(payload.tenant_host)
    if organization is None:
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    return schema.OIDCConfirmDescriptionSchema(
        tenant_host=payload.tenant_host, organization_name=organization.name, email=user.email
    )


def confirm_pending_login(token: str, cookie_value: str | None, origin: str | None) -> str:
    """Confirm a tenant sign-in: consume the pending token and return the URL on the tenant host.

    The URL carries the 60 s ``oidc-login-tenant`` hand-off token, redeemed at ``/auth/oidc/exchange``.

    Raises:
        AuthenticationFailed: 401 when a check fails or the token was already used (see :func:`_load_pending`).
    """
    payload, user = _load_pending(token, cookie_value, origin, burn=True)
    with transaction.atomic():
        try:
            consume_one_shot_token(token)  # refuses the loser of two concurrent confirmations
        except HttpError:
            raise AuthenticationFailed(_INVALID_LOGIN_TOKEN) from None
        hand_off = create_oidc_login_tenant_token(
            user_id=str(user.id),
            return_url=payload.return_url,
            jti=uuid4().hex,
            tenant_host=payload.tenant_host,
            tenant_session_iat=int(time.time()),
            exchange_binding=payload.exchange_binding,
        )
    logger.info("oidc_tenant_login_confirmed", user_id=str(user.id), tenant_host=payload.tenant_host)
    # Same origin rule as every other tenant link (``CUSTOM_DOMAIN_URL_TEMPLATE``, ``https://{hostname}`` in prod).
    origin = frontend_base_url_for_domain(payload.tenant_host, True)
    return f"{origin}/auth/callback?token={hand_off}"


def redeem_login_token(token: str, binding: str | None = None) -> tuple[TokenObtainPairOutputSchema | str, str]:
    """Exchange a one-time login token for the normal access/refresh pair. Single use.

    The token is bound to the browser that started the sign-in (#1897): when it carries an
    ``exchange_binding``, ``binding`` must be the secret whose SHA-256 that is. With
    ``OIDC_EXCHANGE_REQUIRE_BINDING`` on, a token without one is refused too. Every such refusal burns
    the token. The hash comes from whoever built the ``/start`` link, so a refused token must not stay
    redeemable for the holder of some other secret. (The confirm cookie in :func:`_load_pending` is the
    opposite case: the API picks that secret, so a mismatch there does not burn.) The checks run before
    any user lookup and before the 2FA challenge.

    For an account with 2FA the first item is instead the temporary OTP token (a ``str``) that the
    client exchanges, with the TOTP code, at ``POST /auth/token/pair/otp``. The code is never checked
    here: a wrong one at that step burns the temporary token, and the client restarts the OIDC sign-in.

    The failure path consumes the token *outside* the atomic block on purpose: raising inside
    it would roll the blacklist row back and leave the token redeemable (mirrors
    ``account.reset_password``).
    """
    from accounts.service.auth import get_temporary_otp_jwt, get_token_pair_for_user
    from accounts.service.global_ban_service import is_email_globally_banned

    payload = validate_oidc_exchange_token(token)
    if payload.exchange_binding is not None:
        if not (
            binding is not None
            and binding.isascii()
            and secrets.compare_digest(_binding(binding), payload.exchange_binding)
        ):
            logger.warning("oidc_exchange_binding_mismatch")
            blacklist_token(token)
            raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    elif settings.OIDC_EXCHANGE_REQUIRE_BINDING:
        logger.warning("oidc_exchange_binding_missing")
        blacklist_token(token)
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    check_blacklist(payload.jti)
    user = RevelUser.objects.filter(id=payload.user_id, is_active=True).first()
    # Re-check the global ban at redemption time — a ban added after the callback must block the login.
    # A credential change (password reset, email-change undo) after the callback voids the hand-off:
    # it has no OutstandingToken row for blacklist_user_tokens to reach. Whole seconds, as in auth_base.
    refused = user is None or _credentials_stale(user, payload.iat) or is_email_globally_banned(user.email)
    session_binding: dict[str, t.Any] = {}
    if isinstance(payload, OIDCLoginTenantPayload):
        # The host comes from the signed token, never from ``Origin``. It must still be active and not
        # re-verified since the confirm step; staff never hold a tenant session started by SSO.
        session_binding = {"tenant_host": payload.tenant_host, "tenant_session_iat": payload.tenant_session_iat}
        claims = {
            tenant_session.TENANT_HOST_CLAIM: payload.tenant_host,
            tenant_session.TENANT_SESSION_IAT_CLAIM: payload.tenant_session_iat,
        }
        refused = (
            refused
            or not tenant_session.is_tenant_session_valid(claims, check_reactivation=True)
            or bool(user and (user.is_staff or user.is_superuser))
        )
    if user is None or refused:
        blacklist_token(token)
        raise AuthenticationFailed(_INVALID_LOGIN_TOKEN)
    with transaction.atomic():
        consume_one_shot_token(token)  # refuses the loser of two concurrent redemptions
        if user.totp_active:
            logger.info("oidc_login_totp_challenge", user_id=str(user.id))
            return get_temporary_otp_jwt(user, **session_binding), payload.return_url
        return get_token_pair_for_user(user, **session_binding), payload.return_url


def _picture_fetch_url(url: str) -> str:
    """Google's ``picture`` claim is a 96px square (``=s96-c``); ask for the 400px preview size instead."""
    host = urlsplit(url).hostname or ""
    if host == "googleusercontent.com" or host.endswith(".googleusercontent.com"):
        return _GOOGLE_PICTURE_SIZE_RE.sub("=s400-c", url)
    return url


def fetch_profile_picture(user: RevelUser, url: str) -> None:
    """Download the IdP ``picture`` claim into ``user.profile_picture``. Best effort: any problem is logged and dropped.

    Runs from a Celery task after account creation, so it must never fail the login. The bytes go
    through ``safe_save_uploaded_file`` and get the same validators, EXIF strip, malware scan and
    thumbnails as a user upload. Never overwrites a picture the user set in the meantime.
    """
    if user.profile_picture:
        return
    try:
        response = safe_request("GET", _picture_fetch_url(url), max_bytes=PICTURE_MAX_BYTES)
    except BlockedTargetError, ValueError:  # ValueError: ``urlsplit`` on a malformed claim URL
        logger.warning("oidc_picture_url_refused", user_id=str(user.id))
        return
    except SafeHTTPError as e:
        logger.warning("oidc_picture_fetch_failed", user_id=str(user.id), error=str(e))
        return
    if not 200 <= response.status_code < 300:
        logger.warning("oidc_picture_fetch_failed", user_id=str(user.id), error=f"status {response.status_code}")
        return
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    extension = _PICTURE_EXTENSIONS.get(content_type)
    if extension is None:
        logger.warning("oidc_picture_not_an_image", user_id=str(user.id), content_type=content_type)
        return
    if response.truncated:
        logger.warning("oidc_picture_too_large", user_id=str(user.id))
        return
    body = response.body
    file = SimpleUploadedFile(f"oidc.{extension}", body, content_type=content_type)
    with transaction.atomic():
        # Re-read under lock: an upload that landed during the download must win over this one.
        locked = RevelUser.objects.select_for_update().filter(pk=user.pk).first()
        if locked is None or locked.profile_picture:
            return
        try:
            safe_save_uploaded_file(instance=locked, field="profile_picture", file=file, uploader=locked)
        except DjangoValidationError as e:
            logger.warning("oidc_picture_invalid", user_id=str(user.id), error=error_summary(e))
            return
    logger.info("oidc_picture_saved", user_id=str(user.id))


def provider_display_name(key: str) -> str:
    """Display name for a provider key; falls back to the title-cased key if it was removed from config."""
    for provider in settings.OIDC_PROVIDERS:
        if provider.key == key:
            return str(provider.name)
    return key.title()


def list_identities(user: RevelUser) -> QuerySet[ExternalIdentity]:
    """The user's linked identities, oldest first."""
    return user.external_identities.order_by("created_at")


@transaction.atomic
def unlink_identity(user: RevelUser, provider: str) -> None:
    """Remove the identity linked for ``provider`` unless it is the account's only way in.

    Serialised per user (row lock) so two concurrent unlinks cannot both see "another
    identity remains" and strand the account.
    """
    get_object_or_404(RevelUser.objects.select_for_update(), pk=user.pk)
    identity = user.external_identities.filter(provider=provider).first()
    if identity is None:
        raise Http404("Unknown identity.")
    has_other = user.external_identities.exclude(pk=identity.pk).exists()
    # has_usable_password() is True for password == "" (legacy IdP-created users never set
    # one), so also require a non-empty password field before treating it as usable.
    if not (user.password and user.has_usable_password()) and not has_other:
        raise HttpError(400, str(_("Set a password before unlinking your only sign-in method.")))
    identity.delete()
    user.identities_changed_at = timezone.now()
    user.save(update_fields=["identities_changed_at"])
    logger.info("oidc_identity_unlinked", user_id=str(user.id), provider=provider)
