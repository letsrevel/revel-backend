"""Thin subclasses of DOT's protocol views (spec §8.1).

Everything user-facing lives elsewhere: the consent screen is a ninja controller, and DOT's
own session-based authorize view is never mounted — both discovery documents advertise the
SvelteKit page instead. Gating, throttling and caching are applied per route in ``urls.py``,
so that module is the single readable table of what protects each endpoint.
"""

import functools
import json
import typing as t

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from oauth2_provider.views import (
    ConnectDiscoveryInfoView,
    DynamicClientRegistrationManagementView,
    DynamicClientRegistrationView,
    OAuthProtectedResourceMetadataView,
    OAuthServerMetadataView,
)

from oauth.models import OAuthApplication
from oauth.service.app_service import VERIFIED_RESET_FIELDS, apply_trusted_client, match_trusted_client, unverify
from oauth.utils import oauth_provider_enabled

# The dynamic-registration counter is keyed per UTC day. A 26-hour TTL covers the 24-hour
# window plus clock skew between app servers, so today's bucket can never expire while it is
# still today (which would silently reset the cap mid-day).
_DCR_COUNTER_TTL_SECONDS = 26 * 3600


def provider_required(view: t.Callable[..., HttpResponse]) -> t.Callable[..., HttpResponse]:
    """404 unless the OAuth provider is enabled.

    Credential presence is the feature flag (ADR-0008), and with it unset every protocol
    route must 404. DOT's own ``OIDCOnlyMixin`` covers only its OIDC views, keys off
    ``OIDC_ENABLED`` rather than the signing key, and raises ``ImproperlyConfigured`` instead
    of 404 while ``DEBUG`` is on — so this is applied uniformly to every route.

    ``functools.wraps`` is load-bearing, not cosmetic: ``View.as_view()`` copies the attributes
    decorators leave on ``dispatch`` onto the view function, and ``CsrfViewMiddleware`` reads
    ``csrf_exempt`` off that function. A wrapper that did not copy ``__dict__`` would silently
    re-arm CSRF on DOT's ``csrf_exempt`` protocol views, 403-ing every POST to ``/o/token``.

    Args:
        view: The view to wrap.

    Returns:
        The wrapped view.
    """

    @functools.wraps(view)
    def wrapped(request: HttpRequest, *args: t.Any, **kwargs: t.Any) -> HttpResponse:
        if not oauth_provider_enabled():
            return JsonResponse({"error": "not_found"}, status=404)
        return view(request, *args, **kwargs)

    return wrapped


def mcp_enabled_required(view: t.Callable[..., HttpResponse]) -> t.Callable[..., HttpResponse]:
    """404 (never cached) unless ``MCP_ENABLED`` is on.

    Sits inside ``provider_required`` and outside the cache decorator, so the 404 carries ``no-store`` and no
    cache header from the view. ``functools.wraps`` is needed for the same reason as in ``provider_required``.

    Args:
        view: The view to wrap.

    Returns:
        The wrapped view.
    """

    @functools.wraps(view)
    def wrapped(request: HttpRequest, *args: t.Any, **kwargs: t.Any) -> HttpResponse:
        if not settings.MCP_ENABLED:
            response = JsonResponse({"error": "not_found"}, status=404)
            response["Cache-Control"] = "no-store"
            return response
        return view(request, *args, **kwargs)

    return wrapped


class McpProtectedResourceMetadataView(OAuthProtectedResourceMetadataView):  # type: ignore[misc]
    """RFC 9728 metadata for ``/mcp``: the root document with ``resource`` set to ``{ISSUER}/mcp``.

    MCP hosts discover this path-suffixed document from the ``resource_metadata`` challenge on ``/mcp`` and then
    ask for tokens bound to that ``resource`` (RFC 8707). ``mcp_enabled_required`` 404s it while ``MCP_ENABLED`` is off.
    """

    def get_resource(self, request: HttpRequest) -> str:
        """The MCP endpoint URL, not the bare issuer."""
        return f"{settings.OAUTH_ISSUER}/mcp"


class _FrontendAuthorizeMixin:
    """Point ``authorization_endpoint`` at the SvelteKit consent page.

    DOT's ``AuthorizationView`` is deliberately not mounted (spec §8.1), so ``reverse()`` on
    its URL name would raise ``NoReverseMatch`` and both discovery documents would fail.
    """

    def _get_endpoint_url(self, request: HttpRequest, view_name: str, required: bool = False) -> str | None:
        """Mirror of ``ServerMetadataViewMixin._get_endpoint_url`` for the authorize endpoint only."""
        if view_name == "authorize":
            return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/oauth/authorize"
        return t.cast(str | None, super()._get_endpoint_url(request, view_name, required))  # type: ignore[misc]


class RevelConnectDiscoveryInfoView(_FrontendAuthorizeMixin, ConnectDiscoveryInfoView):  # type: ignore[misc]
    """OIDC discovery document with our frontend as the authorization endpoint."""


class RevelAuthorizationServerMetadataView(_FrontendAuthorizeMixin, OAuthServerMetadataView):  # type: ignore[misc]
    """RFC 8414 metadata with our frontend as the authorization endpoint."""


class RevelDynamicClientRegistrationView(DynamicClientRegistrationView):  # type: ignore[misc]
    """DOT's DCR view plus an instance-wide daily cap and a hard "no owner" rule.

    Per-IP throttling is applied in ``urls.py``; the cap below is the instance-wide backstop
    a botnet spread across many IPs would otherwise walk past.
    """

    def post(self, request: HttpRequest, *args: t.Any, **kwargs: t.Any) -> HttpResponse:
        """Register a client, refusing once the instance's daily cap is spent."""
        key = f"oauth:dcr:{timezone.now():%Y%m%d}"
        cache.add(key, 0, timeout=_DCR_COUNTER_TTL_SECONDS)
        if cache.incr(key) > settings.OAUTH_DCR_DAILY_CAP:
            cache.decr(key)
            return JsonResponse(
                {"error": "slow_down", "error_description": str(_("Registration cap reached."))}, status=429
            )
        # spec §6.1: a dynamically registered app has no owner, and ``OAuthApplication.clean()``
        # enforces that. DOT's view would otherwise copy a session-authenticated ``request.user``
        # onto the application and fail its own ``full_clean()`` with 400 invalid_client_metadata
        # (R-34/R-58) — reachable from any browser logged into ``/admin/``. Blanking the user here
        # is safe because we ship ``AllowAllDCRPermission``; a deployment that swaps in
        # ``IsAuthenticatedDCRPermission`` would have to move this below the permission check.
        request.user = AnonymousUser()
        response = t.cast(HttpResponse, super().post(request, *args, **kwargs))
        # The cap is a budget of registrations, not of attempts: a few dozen IPs sending
        # deliberate garbage would otherwise burn the instance-wide allowance for the rest of
        # the UTC day and lock out legitimate clients. Refunding a rejected attempt keeps the
        # counter and the rows in step; the per-IP throttle is what limits garbage.
        if response.status_code != 201:
            cache.decr(key)
            return response
        body = json.loads(response.content)
        app = OAuthApplication.objects.get(client_id=body["client_id"])
        if apply_trusted_client(app):
            body["client_name"] = app.name
            return JsonResponse(body, status=201)
        return response


class RevelDynamicClientRegistrationManagementView(DynamicClientRegistrationManagementView):  # type: ignore[misc]
    """DOT's RFC 7592 management view plus the rule that a changed name or redirect target voids ``verified``.

    The exception is a client whose redirect URIs all belong to one trusted vendor: it stays verified and
    its name is forced again.
    """

    def put(self, request: HttpRequest, client_id: str, *args: t.Any, **kwargs: t.Any) -> HttpResponse:
        """Replace the client metadata; clear ``verified`` when a reviewed field changed."""
        # The row lock makes the snapshot the version the PUT replaces: an operator's approval waits for
        # the commit, so it can only land on the new version.
        with transaction.atomic():
            locked = OAuthApplication.objects.select_for_update().filter(client_id=client_id).first()
            before = {f: getattr(locked, f) for f in VERIFIED_RESET_FIELDS} if locked else None
            was_trusted = match_trusted_client(locked.redirect_uris.split()) if locked else None
            response = t.cast(HttpResponse, super().put(request, client_id, *args, **kwargs))
            if before is not None and response.status_code == 200:
                app = OAuthApplication.objects.get(client_id=client_id)
                # Same vendor before and after: keep the force-named identity and leave ``verified`` as staff
                # left it. Newly trusted (was untrusted): verify. Vendor A -> vendor B: not an edit within one
                # identity, so it takes the clear-verified path below (existing grants must not change vendor).
                now_trusted = match_trusted_client(app.redirect_uris.split())
                if now_trusted is not None and (was_trusted is None or was_trusted is now_trusted):
                    apply_trusted_client(app, verify=was_trusted is None)
                    body = json.loads(response.content)
                    body["client_name"] = app.name
                    return JsonResponse(body, status=200)
                if any(before[f] != getattr(app, f) for f in VERIFIED_RESET_FIELDS):
                    unverify(app)
        return response
