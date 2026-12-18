import functools
import hashlib
import hmac
import typing as t
from dataclasses import dataclass

import structlog
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.http import HttpRequest
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from ninja_extra import status
from ninja_extra.exceptions import APIException
from ninja_jwt.exceptions import InvalidToken

from .auth_base import BaseJWTAuth, PermissionDenied, SessionRevoked

logger = structlog.get_logger(__name__)


class I18nJWTAuth(BaseJWTAuth):
    """JWT authentication that activates user's preferred language.

    This authentication class extends BaseJWTAuth to automatically activate
    the authenticated user's preferred language for the request. This allows
    all API responses, error messages, and emails to be sent in the user's
    chosen language. Also inherits permission checking capabilities from BaseJWTAuth.

    The language is activated immediately after successful JWT validation,
    before the view handler executes, ensuring all translations work correctly.

    Usage:
        @route.get("/endpoint", auth=I18nJWTAuth())
        def my_endpoint(request):
            # User's language is already activated
            return {"message": str(_("Hello!"))}

        # With email verification requirement:
        @route.post("/create-org", auth=I18nJWTAuth(requires_verified_email=True))
        def create_org(request):
            # Only users with verified emails can access this
            ...
    """

    def authenticate(self, request: HttpRequest, token: str) -> t.Any:
        """Authenticate the request and activate user's language preference.

        Args:
            request: The HTTP request object
            token: The JWT token string

        Returns:
            The authenticated user object

        Raises:
            AuthenticationFailed: If authentication fails
            InvalidToken: If the token is invalid
            PermissionDenied: If user doesn't meet required criteria
        """
        user = super().authenticate(request, token)

        # Activate user's preferred language if set
        if user and hasattr(user, "language"):
            user_language = getattr(user, "language", None)
            if user_language:
                translation.activate(user_language)
                request.LANGUAGE_CODE = user_language

        return user


class OptionalAuth(I18nJWTAuth):
    """Optional JWT authentication with i18n support.

    Allows endpoints to work with or without authentication:
    - If JWT token present: Authenticates user and activates their language preference
    - If no JWT token: Sets request.user to AnonymousUser and continues

    This is useful for public endpoints that show different content based on authentication
    status (e.g., public events vs member-only events).

    Usage:
        @api_controller("/events", auth=OptionalAuth())
        class EventController:
            def list_events(self, request):
                # Works for both authenticated and anonymous users
                user = request.user  # Could be RevelUser or AnonymousUser
    """

    def __call__(self, request: HttpRequest) -> t.Any | None:
        """Overrides I18nJWTAuth __call__ to provide optional auth."""
        headers = request.headers
        auth_value = headers.get(self.header)
        if not auth_value:
            request.user = AnonymousUser()
            return request.user
        parts = auth_value.split(" ")

        if parts[0].lower() != self.openapi_scheme:
            if settings.DEBUG:
                logger.error(f"Unexpected auth - '{auth_value}'")
            return None
        token = " ".join(parts[1:])
        try:
            return self.authenticate(request, token)
        except SessionRevoked:
            # A revoked session (e.g. bound to a custom domain that stopped serving): public content stays public.
            request.user = AnonymousUser()
            return request.user


@dataclass(frozen=True)
class OAuthPrincipal:
    """``request.auth`` for a request authenticated with a third-party app token.

    Attributes:
        client_id: The ``OAuthApplication.client_id`` the token was issued to.
        scopes: The scopes granted at issue time (see ``ScopedJWTAuth``).
    """

    client_id: str
    scopes: frozenset[str]


def request_uses_app_token(request: t.Any) -> bool:
    """Whether ``request`` was authenticated with a third-party app token (not a session JWT).

    The one place that tells the two principals apart. ``None`` (a schema built outside a request) is not an app token.
    """
    return isinstance(getattr(request, "auth", None), OAuthPrincipal)


class InvalidBearerToken(APIException):
    """401 for a rejected app token, with the RFC 6750 / RFC 9728 challenge header.

    Rendered by ``oauth.exception_handlers``, which copies ``www_authenticate`` onto
    the response. The body stays deliberately generic: a client cannot tell an unknown
    token from an expired one, a deactivated app or a deactivated user.
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    default_detail = _("Invalid or expired token.")
    #: The RFC 6750 §3.1 ``error`` attribute of the challenge; ``None`` omits it.
    error: str | None = "invalid_token"

    def __init__(self) -> None:
        """Build the challenge from the configured issuer."""
        super().__init__(str(self.default_detail))
        params: list[str] = []
        if self.error:
            params.append(f'error="{self.error}"')
        # RFC 9728 §5.1: the parameter must be an absolute URI, so it is omitted rather
        # than emitted relative when no issuer is configured.
        if settings.OAUTH_ISSUER:
            params.append(f'resource_metadata="{settings.OAUTH_ISSUER}/.well-known/oauth-protected-resource"')
        self.www_authenticate = "Bearer" + (" " + ", ".join(params) if params else "")


class MissingBearerToken(InvalidBearerToken):
    """401 for a request that carried no credentials at all.

    RFC 6750 §3.1 says such a response "SHOULD NOT include an error code", so the challenge is
    the bare scheme plus the RFC 9728 ``resource_metadata`` pointer. That pointer is the whole
    point: an MCP host's very first call carries no token, and the pointer is how it discovers
    where to obtain one (developer guide, "Connecting an MCP host", step 1).
    """

    default_detail = _("Authentication credentials were not provided.")
    error = None


# An app's ``last_used_at`` powers the Connected Apps screen, not billing, so it is
# written at most once per window rather than on every request.
_LAST_USED_BUMP_SECONDS = 60


class ScopedJWTAuth(I18nJWTAuth):
    """Session JWT first; on failure hand the bearer to django-oauth-toolkit (spec §7.2).

    Controllers opt in by using this class. Every controller left on ``I18nJWTAuth`` or
    ``OptionalAuth`` therefore refuses app tokens by construction, which is the whole
    safety argument: reaching a new surface with an app token requires an explicit,
    reviewable change of auth class.
    """

    def __call__(self, request: HttpRequest) -> t.Any:
        """Challenge a credential-less request while the provider is on; otherwise defer to ninja.

        ninja's ``HttpBearer`` returns ``None`` for a missing header and the API then renders a
        bare 401 with no ``WWW-Authenticate`` at all. RFC 6750 §3 requires the challenge on
        every 401 a protected resource sends, and the RFC 9728 ``resource_metadata`` parameter
        it carries is what an MCP host follows on first contact. With the provider off the
        metadata URL is a 404, so the session-only 401 stays exactly what it was.

        Args:
            request: The HTTP request object.

        Returns:
            Whatever ``authenticate`` returns for a request that does carry a bearer.

        Raises:
            MissingBearerToken: No ``Authorization`` header and the provider is enabled.
        """
        if not request.headers.get(self.header):
            from oauth.utils import oauth_provider_enabled

            if oauth_provider_enabled():
                raise MissingBearerToken()
        return super().__call__(request)

    def authenticate(self, request: HttpRequest, token: str) -> t.Any:
        """Authenticate a session JWT, else a DOT app token.

        Args:
            request: The HTTP request object.
            token: The bearer token string.

        Returns:
            The authenticated user for a session JWT, or an ``OAuthPrincipal`` for an
            app token.

        Raises:
            InvalidToken: The bearer is a failed session JWT (shape-wise or because the
                provider is switched off), re-raised untouched.
            InvalidBearerToken: The bearer reached DOT and was refused.
            PermissionDenied: The route requires a verified email and the user has none.
        """
        try:
            return super().authenticate(request, token)
        except InvalidToken:
            # Shape heuristic: a session JWT is three base64url segments joined by dots,
            # while a DOT access token is 30 characters from oauthlib's
            # UNICODE_ASCII_CHARACTER_SET (letters and digits only, verified against
            # oauthlib 3.x ``generate_token``) and so can never contain a dot. Keep this
            # in sync if ACCESS_TOKEN_GENERATOR is ever set to a dotted format.
            # Consequence, intended: an *expired* session JWT fails here without ever
            # reaching DOT, while a malformed non-JWT bearer falls through to DOT.
            if token.count(".") == 2:
                raise
            from oauth.utils import oauth_provider_enabled

            if not oauth_provider_enabled():
                raise
        return self._authenticate_app_token(request)

    def _authenticate_app_token(self, request: HttpRequest) -> OAuthPrincipal:
        """Validate the bearer as a DOT access token and build the principal.

        No scope checking happens here — that is the permission layer's job. DOT is
        asked for "any valid token" and the route's scope requirement is enforced by
        ``RequireScope`` / the permission classes.

        Args:
            request: The HTTP request carrying the bearer header.

        Returns:
            The principal for the validated token.

        Raises:
            InvalidBearerToken: The token is unknown, expired, userless, issued for a
                deactivated app or user, a non-guest user without a verified email, a DCR
                registration token, or the route demands
                staff/superuser (which an app token never is).
            PermissionDenied: The route requires a verified email and the user has none.
        """
        from django.utils import timezone
        from oauth2_provider.settings import oauth2_settings

        access_token = self._access_token_from_mcp_dispatch(request)
        if access_token is None:
            # ``scopes=[]`` means "any valid token": DOT's ``allow_scopes`` short-circuits to
            # True on an empty required list, so this asserts token validity only.
            valid, oauth_request = _oauthlib_core().verify_request(request, scopes=[])
            if not valid:
                raise InvalidBearerToken()
            access_token = oauth_request.access_token
            # Kept for the MCP dispatcher (``mcp_server.dispatch``), which hands it to its in-process sub-requests.
            request._oauth_access_token = access_token  # type: ignore[attr-defined]
        user = access_token.user
        # ``access_token.scope.split()``, NOT ``access_token.scopes``: that property filters
        # the stored string through the scopes backend, and ``RegistryScopes`` does not know
        # DOT's DCR registration scope — so the guard below would be dead code. Using the raw
        # string also means the principal reflects what was granted at issue time, not the
        # app's current ``allowed_scopes``; shrinking those revokes the live tokens instead.
        scopes = frozenset(access_token.scope.split())
        # ``application`` is a nullable FK and DOT's own validator explicitly tolerates a null
        # one, but an app-less token is by definition not a third-party app credential — and
        # there would be no ``client_id`` to build a principal from. Refuse rather than crash.
        app = access_token.application
        # ``is_usable`` is also part of DOT's ``verify_request``; repeating it here keeps a deactivated app
        # refused on the MCP sub-request path, which skips that step.
        if (
            user is None
            or not user.is_active
            or app is None
            or not app.is_usable(request)
            or oauth2_settings.DCR_REGISTRATION_SCOPE in scopes
        ):
            raise InvalidBearerToken()
        # Same rule as password login and refresh rotation (``accounts.service.auth.is_session_allowed``),
        # checked inline because ``common`` never imports from apps: an unverified non-guest account holds
        # no long-lived credential, on any route.
        if not (user.guest or user.email_verified):
            raise InvalidBearerToken()
        # An app token is never a staff credential (spec §7.2). Deliberately a 401, not
        # the 403 the session path returns: the token itself is unusable here.
        if self.is_staff or self.is_superuser:
            raise InvalidBearerToken()
        if self.requires_verified_email and not user.email_verified:
            raise PermissionDenied(str(_("Email verification required.")))

        request.user = user
        if user.language:
            translation.activate(user.language)
            request.LANGUAGE_CODE = user.language
        if settings.FEATURE_OBSERVABILITY:
            structlog.contextvars.bind_contextvars(user_id=str(user.pk), oauth_client_id=app.client_id)
        now = timezone.now()
        if app.last_used_at is None or (now - app.last_used_at).total_seconds() > _LAST_USED_BUMP_SECONDS:
            type(app).objects.filter(pk=app.pk).update(last_used_at=now)
        return OAuthPrincipal(client_id=app.client_id, scopes=scopes)

    def _access_token_from_mcp_dispatch(self, request: HttpRequest) -> t.Any | None:
        """Return the token the MCP dispatcher already verified for this sub-request, else ``None``.

        ``POST /mcp`` runs a tool by calling the tool's REST route in process. The token is bound to
        ``{ISSUER}/mcp`` (RFC 8707), and DOT prefix-matches that audience against the request URI, so
        on the sub-request's ``/api/...`` path DOT would refuse a perfectly good token. The audience was
        checked once, on the real ``/mcp`` request. Only that one step (``verify_request``) is skipped:
        every check after it in ``_authenticate_app_token`` still runs on this token.

        The marker is a Python attribute that only ``mcp_server.dispatch`` sets, on a request object it
        builds itself. It cannot come from headers, query parameters or the WSGI environ. The token must
        also equal the bearer string the sub-request carries and must not be expired.

        Args:
            request: The request being authenticated.

        Returns:
            The verified ``AccessToken``, or ``None`` when the request is not an MCP sub-request.
        """
        parent = getattr(request, "_mcp_dispatch_token", None)
        if parent is None:
            return None
        header = request.headers.get(self.header, "")
        scheme, _sep, bearer = header.partition(" ")
        if scheme.lower() != "bearer" or parent.is_expired():
            return None
        # Hashed-at-rest storage (RFC 9700) leaves ``parent.token`` blank, so compare the SHA-256 checksum DOT
        # looks tokens up by, in constant time.
        digest = hashlib.sha256(bearer.strip().encode("utf-8")).hexdigest()
        if not hmac.compare_digest(digest, str(parent.token_checksum)):
            return None
        return parent


@functools.lru_cache(maxsize=1)
def _oauthlib_core() -> t.Any:
    """Return the process-wide ``OAuthLibCore``.

    ``get_oauthlib_core()`` builds a validator and an oauthlib ``Server`` on every call,
    and both are stateless once constructed, so the instance is cached for the process.
    """
    from oauth2_provider.oauth2_backends import get_oauthlib_core

    return get_oauthlib_core()


@receiver(setting_changed)
def _reset_oauthlib_core(**kwargs: t.Any) -> None:
    """Drop the cached core when settings change, mirroring DOT's own reload receiver.

    ``setting_changed`` is emitted only by Django's test utilities (``override_settings``
    and pytest-django's ``settings`` fixture), never on a production request path. The
    signal is not filtered by key because the core is built from several settings and a
    rebuild is cheap compared with reasoning about which ones matter.
    """
    _oauthlib_core.cache_clear()
