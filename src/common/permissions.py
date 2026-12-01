"""Reusable ninja_extra permission classes that do not depend on any app."""

from django.http import HttpRequest
from django.utils.translation import gettext as _
from ninja_extra import ControllerBase
from ninja_extra.permissions import BasePermission


class NotImpersonated(BasePermission):
    """Refuse (403) a request made with an impersonation access token.

    ``BaseJWTAuth`` stores the validated claims on ``request.jwt_claims``. A request without claims
    (no JWT auth ran) is refused too: without claims we cannot tell, so the guard fails closed.
    Use it as ``permissions=[NotImpersonated]``. A route's ``permissions`` replace the controller's,
    so list the controller's own permissions as well.
    """

    @property
    def message(self) -> str:
        """Translate per request, in the active language."""
        return str(_("This action is not available in an impersonated session."))

    def has_permission(self, request: HttpRequest, controller: ControllerBase) -> bool:
        """Return False when the claims are missing or mark the session as impersonated."""
        claims = getattr(request, "jwt_claims", None)
        return claims is not None and not claims.get("is_impersonated")
