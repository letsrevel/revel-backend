from datetime import timedelta

from decouple import Csv, config

from revel.oidc_config import load_oidc_providers

from .base import DEBUG

GOOGLE_SSO_ALLOWABLE_DOMAINS = ["*"]

GOOGLE_SSO_CLIENT_ID = config("GOOGLE_SSO_CLIENT_ID", "fake-id")
GOOGLE_SSO_CLIENT_SECRET = config("GOOGLE_SSO_CLIENT_SECRET", "fake-secret")
GOOGLE_SSO_PROJECT_ID = config("GOOGLE_SSO_PROJECT_ID", "fake-project-id")

# Admin Google sign-in admits an EXISTING, active, staff or superuser account whose Google email is verified.
# It never creates accounts. The STAFF/SUPERUSER lists below no longer admit anyone on their own, and
# GOOGLE_SSO_ALWAYS_UPDATE_USER_DATA has no effect: the library applies the lists and the data update only on
# its user-creation path, which auto-create off skips.
GOOGLE_SSO_AUTO_CREATE_USERS = False
GOOGLE_SSO_PRE_VALIDATE_CALLBACK = "accounts.utils.google_sso.staff_only"
GOOGLE_SSO_ALWAYS_UPDATE_USER_DATA = True

GOOGLE_SSO_SUPERUSER_LIST = [
    _email for _email in config("GOOGLE_SSO_SUPERUSER_LIST", cast=Csv(), default="me@example.com,") if "@" in _email
]
_GOOGLE_SSO_STAFF_LIST = [_email for _email in config("GOOGLE_SSO_STAFF_LIST", cast=Csv(), default="") if "@" in _email]
GOOGLE_SSO_STAFF_LIST = GOOGLE_SSO_SUPERUSER_LIST + _GOOGLE_SSO_STAFF_LIST

SSO_SHOW_FORM_ON_ADMIN_PAGE = config("SSO_SHOW_FORM_ON_ADMIN_PAGE", cast=bool, default=True)

# more settings: https://megalus.github.io/django-google-sso/settings/

# Generic OpenID Connect login (see docs/superpowers/specs/2026-09-02-oidc-relying-party-design.md
# and ADR-0016). Empty tuple = SSO off. The django-google-sso settings above remain for the
# Django admin login page only.
OIDC_PROVIDERS = load_oidc_providers(config, debug=DEBUG)
OIDC_LOGIN_TOKEN_LIFETIME = timedelta(seconds=config("OIDC_LOGIN_TOKEN_LIFETIME_SECONDS", default=60, cast=int))

# Rollout switch for #1897. The frontend sends the SHA-256 of a per-sign-in secret (kept in its own cookie) as
# ``binding_hash`` on ``/auth/oidc/{provider}/start`` and posts the secret to ``/auth/oidc/exchange``. A token that
# carries a binding is always checked. When this is on, a token WITHOUT a binding is refused too. Ship it off, let the
# frontend forward the binding, then turn it on. Wait at least 20 minutes after the frontend release: a sign-in
# started before it can still produce an unbound token through its state (10 min), its pending tenant confirm
# (5 min) and the hand-off token itself (OIDC_LOGIN_TOKEN_LIFETIME; wait longer if you raised it).
OIDC_EXCHANGE_REQUIRE_BINDING = config("OIDC_EXCHANGE_REQUIRE_BINDING", default=False, cast=bool)
