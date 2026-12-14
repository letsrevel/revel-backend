"""Reusable ninja_extra permission classes that do not depend on any app."""

from django.http import HttpRequest
from django.utils.translation import gettext as _
from ninja_extra import ControllerBase
from ninja_extra.permissions import BasePermission


class NotImpersonated(BasePermission):
    """Refuse (403) a request made with an impersonation access token.

    ``BaseJWTAuth`` stores the validated claims on ``request.jwt_claims``. A request without claims
    (no JWT auth ran) is refused too: without claims we cannot tell, so the guard fails closed.
    The body is ``{"detail": ..., "code": "impersonated_session"}``.
    Use it as ``permissions=[NotImpersonated]``. A route's ``permissions`` replace the controller's,
    so list the controller's own permissions as well.
    """

    @property
    def message(self) -> dict[str, str]:
        """Translate per request, in the active language; the code tells this 403 apart from other refusals."""
        return {
            "detail": str(_("This action is not available in an impersonated session.")),
            "code": "impersonated_session",
        }

    def has_permission(self, request: HttpRequest, controller: ControllerBase) -> bool:
        """Return False when the claims are missing or mark the session as impersonated."""
        claims = getattr(request, "jwt_claims", None)
        return claims is not None and not claims.get("is_impersonated")


class NotTenantSession(BasePermission):
    """Refuse (403) a request made with a tenant-session access token.

    A session issued on an organization's custom domain carries a ``tenant_host`` claim and dies
    with the domain. Routes that mint a credential which would outlive that session use this guard.
    ``BaseJWTAuth`` stores the validated claims on ``request.jwt_claims``. A request without claims is
    let through: it is not a JWT session at all (for example an OAuth app token on a ``ScopedJWTAuth``
    route), so it cannot be a tenant session. Pair it with the route's auth, never use it alone.
    The body is ``{"detail": ..., "code": "tenant_session"}``.
    Use it as ``permissions=[NotTenantSession]``. A route's ``permissions`` replace the controller's,
    so list the controller's own permissions as well.
    """

    @property
    def message(self) -> dict[str, str]:
        """Translate per request, in the active language; the code tells this 403 apart from other refusals."""
        return {
            "detail": str(_("This action requires signing in on the main site.")),
            "code": "tenant_session",
        }

    def has_permission(self, request: HttpRequest, controller: ControllerBase) -> bool:
        """Return False when the JWT claims carry the tenant-host claim."""
        claims = getattr(request, "jwt_claims", None) or {}
        # Same string as accounts.service.tenant_session.TENANT_HOST_CLAIM; common must not import accounts.
        return "tenant_host" not in claims
