"""OAuth 2.1 / OpenID Connect *provider* (django-oauth-toolkit).

Credential presence is the feature flag (ADR-0008): the provider is enabled iff
``OIDC_SIGNING_KEY_PATH`` points at an RSA private key PEM. With it unset every provider route answers 404.
See docs/superpowers/specs/2026-09-14-oauth-provider-design.md §5.
"""

import json
import typing as t
from pathlib import Path

from decouple import Csv, config
from django.core.exceptions import ImproperlyConfigured

OIDC_SIGNING_KEY_PATH: str = config("OIDC_SIGNING_KEY_PATH", default="")
OIDC_SIGNING_KEYS_INACTIVE_PATHS: list[str] = config("OIDC_SIGNING_KEYS_INACTIVE_PATHS", default="", cast=Csv())
# The API origin, e.g. https://api.letsrevel.io — the OIDC issuer and the RFC 9728 resource
# identifier. Normalised HERE and nowhere else: every consumer concatenates a rooted path
# onto it, so a configured trailing slash would otherwise emit "https://host//.well-known/…".
OAUTH_ISSUER: str = config("OAUTH_ISSUER", default="").rstrip("/")
OAUTH_MAX_APPS_PER_USER: int = config("OAUTH_MAX_APPS_PER_USER", default=10, cast=int)
OAUTH_DCR_DAILY_CAP: int = config("OAUTH_DCR_DAILY_CAP", default=500, cast=int)
OAUTH_DCR_UNUSED_TTL_HOURS: int = config("OAUTH_DCR_UNUSED_TTL_HOURS", default=24, cast=int)


def _validate_dcr_entry(key: str, entry: t.Any, seen: dict[str, str]) -> None:
    """Raise ``ImproperlyConfigured`` unless ``entry`` is a well-formed vendor entry; ``seen`` maps URI -> vendor."""
    where = f"OAUTH_DCR_TRUSTED_CLIENTS_JSON[{key!r}]"
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
        raise ImproperlyConfigured(f"{where} needs a non-empty string 'name'.")
    uris = entry.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise ImproperlyConfigured(f"{where} needs a non-empty 'redirect_uris' list.")
    for uri in uris:
        if not isinstance(uri, str) or not uri.startswith("https://") or "*" in uri or any(c.isspace() for c in uri):
            raise ImproperlyConfigured(f"{where}: {uri!r} is not an exact https redirect URI.")
        if seen.setdefault(uri, key) != key:
            raise ImproperlyConfigured(f"OAUTH_DCR_TRUSTED_CLIENTS_JSON: {uri!r} belongs to two vendors.")
    homepage = entry.get("homepage_url", "")
    if not isinstance(homepage, str) or len(homepage) > 200:
        raise ImproperlyConfigured(f"{where}: 'homepage_url' must be a string of at most 200 characters.")
    if len(entry["name"]) > 255:
        raise ImproperlyConfigured(f"{where}: 'name' must be at most 255 characters.")


def load_dcr_trusted_clients(raw: str) -> dict[str, dict[str, t.Any]]:
    """Parse and validate ``OAUTH_DCR_TRUSTED_CLIENTS_JSON``, or return the built-in defaults when it is empty.

    Fails at import (startup) on any malformed value: a silent fallback would either trust nothing
    or trust the wrong redirect. Only exact ``https`` URIs are accepted, so no loopback, plain-http
    or wildcard entry can ever make a client verified.
    """
    if not raw.strip():
        return _DEFAULT_DCR_TRUSTED_CLIENTS
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"OAUTH_DCR_TRUSTED_CLIENTS_JSON is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ImproperlyConfigured("OAUTH_DCR_TRUSTED_CLIENTS_JSON must be a JSON object of vendor key -> entry.")
    seen: dict[str, str] = {}
    for key, entry in data.items():
        _validate_dcr_entry(key, entry, seen)
    return t.cast(dict[str, dict[str, t.Any]], data)


# Dynamic clients whose EVERY redirect URI is listed under one vendor are marked ``verified`` and get the
# vendor's display name (the trust anchor is the redirect URI, never the client-supplied name). Exact string
# match only. Each URI comes from the vendor's own documentation:
#   claude:  https://claude.com/docs/connectors/building/authentication ("Callback URLs")
#   chatgpt: https://developers.openai.com/apps-sdk/build/auth (stable redirect URI)
# Gemini and Mistral are absent: no exact, documented callback exists. Add them through the env override.
_DEFAULT_DCR_TRUSTED_CLIENTS: dict[str, dict[str, t.Any]] = {
    "claude": {
        "name": "Claude",
        "homepage_url": "https://claude.ai",
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    },
    "chatgpt": {
        "name": "ChatGPT",
        "homepage_url": "https://chatgpt.com",
        "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
    },
}
OAUTH_DCR_TRUSTED_CLIENTS: dict[str, dict[str, t.Any]] = load_dcr_trusted_clients(
    config("OAUTH_DCR_TRUSTED_CLIENTS_JSON", default="")
)


#: Configured key paths that could not be read (missing, or not readable by this uid), as
#: ``"<path>: <reason>"``. Reported by ``oauth.checks`` as ``oauth.W002`` and consulted by
#: ``oauth.utils.oauth_provider_enabled`` — deliberately NOT raised here. A settings-import
#: crash takes every process down (web, celery, beat, telegram) for what is one optional
#: feature, and the failure is an ordinary deploy mistake: a PEM generated on the host is
#: ``0600`` to the host user while the container runs as uid 997 (the Google Wallet cert
#: precedent). The provider stays off until the file is readable.
OIDC_SIGNING_KEY_ERRORS: list[str] = []


def read_pem(path: str, errors: list[str]) -> str:
    """Read a PEM, or record why it could not be read in ``errors`` and return ``""``."""
    if not path.strip():
        return ""
    try:
        return Path(path).read_text()
    except OSError as exc:
        errors.append(f"{path}: {exc.strerror or exc}")
        return ""


_PRIVATE_KEY = read_pem(OIDC_SIGNING_KEY_PATH, OIDC_SIGNING_KEY_ERRORS)
_INACTIVE_KEYS = [read_pem(p, OIDC_SIGNING_KEY_ERRORS) for p in OIDC_SIGNING_KEYS_INACTIVE_PATHS]
_ENABLED = bool(OIDC_SIGNING_KEY_PATH.strip()) and not OIDC_SIGNING_KEY_ERRORS

OAUTH2_PROVIDER_APPLICATION_MODEL = "oauth.OAuthApplication"

OAUTH2_PROVIDER = {
    "OIDC_ENABLED": _ENABLED,
    "OIDC_RSA_PRIVATE_KEY": _PRIVATE_KEY,
    "OIDC_RSA_PRIVATE_KEYS_INACTIVE": _INACTIVE_KEYS,
    "OIDC_ISS_ENDPOINT": OAUTH_ISSUER,
    "OAUTH2_VALIDATOR_CLASS": "oauth.validator.RevelOAuth2Validator",
    # Absolutizes the userinfo URI for the RFC 8707 audience check; upstream bug #1004, removal #1005.
    "OAUTH2_BACKEND_CLASS": "oauth.backends.RevelOAuthLibCore",
    "SCOPES_BACKEND_CLASS": "oauth.scopes.RegistryScopes",
    # No SCOPES/DEFAULT_SCOPES keys here on purpose: only DOT's SettingsScopes reads them, and
    # we replace it above. The vocabulary and the (empty) defaults both live in oauth/scopes.py
    # — setting them here would be silently ignored.
    "PKCE_REQUIRED": True,
    "ALLOWED_REDIRECT_URI_SCHEMES": ["https", "http"],
    "ALLOW_LOCALHOST_LOOPBACK": True,
    "AUTHORIZATION_CODE_EXPIRE_SECONDS": 60,
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "ID_TOKEN_EXPIRE_SECONDS": 3600,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 30 * 24 * 3600,
    "ROTATE_REFRESH_TOKEN": True,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    "REFRESH_TOKEN_GRACE_PERIOD_SECONDS": 0,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
    "COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT": True,
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_REFRESH_TOKEN": True,
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_MATCHING": True,
    "COMPLIANT_BCP_RFC9700_PKCE_REQUIRED": True,
    # Two distinct keys, and only this one refuses the "plain" code_challenge_method
    # (oauth2_validators._create_authorization_code); PKCE_REQUIRED above only requires PKCE
    # to be *present*. RFC 9700 §2.1.1 and RFC 7636 §4.2 discourage "plain" — it makes the
    # challenge its own verifier, so a leaked code is directly exchangeable — and OAuth 2.1
    # expects S256. DOT defaults it False; leaving it there is what oauth2_provider.W003
    # flags. See R-122.
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    # Deploy-check gate only; it flags any "http" in the schemes list, which loopback needs.
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_SCHEME": False,
    # RFC 8414 metadata lists only the grants an app can use: OAuthApplication.clean() allows only the
    # authorization-code grant, and refresh is not a separate grant type in DOT. DOT's default list also
    # names device_code and client_credentials, which have no endpoint or app here (#1773).
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "DCR_ENABLED": _ENABLED,
    "DCR_REGISTRATION_PERMISSION_CLASSES": ("oauth2_provider.dcr.AllowAllDCRPermission",),
    "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": OAUTH_ISSUER,
    "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [OAUTH_ISSUER] if OAUTH_ISSUER else [],
    "OIDC_RP_INITIATED_LOGOUT_ENABLED": False,
    # DOT's own ``oauth2_provider/admin.py`` registers all five models from these import
    # strings, which it resolves during admin autodiscovery — so they must not be set before
    # ``oauth/admin.py`` exists or every ``manage.py`` invocation breaks (ADR-0018). Without
    # them the Unfold subclasses are dead code and the curated sidebar links 404;
    # ``oauth/tests/test_admin.py`` asserts the registry holds our classes, not DOT's.
    "APPLICATION_ADMIN_CLASS": "oauth.admin.OAuthApplicationAdmin",
    "ACCESS_TOKEN_ADMIN_CLASS": "oauth.admin.OAuthAccessTokenAdmin",
    "GRANT_ADMIN_CLASS": "oauth.admin.OAuthGrantAdmin",
    "ID_TOKEN_ADMIN_CLASS": "oauth.admin.OAuthIDTokenAdmin",
    "REFRESH_TOKEN_ADMIN_CLASS": "oauth.admin.OAuthRefreshTokenAdmin",
}
