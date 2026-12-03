"""Permission classes for the organization webhook routes."""

from django.conf import settings
from django.http import HttpRequest
from django.utils.translation import gettext as _
from ninja_extra import ControllerBase
from ninja_extra.permissions import BasePermission

from webhooks.exceptions import OrgWebhooksDisabledError


class OrgWebhooksEnabled(BasePermission):
    """Answer 404 (code ``org_webhooks_disabled``) on every route it guards while ``WEBHOOKS_ORG_ENABLED`` is off.

    It runs after the controller's auth class, so an anonymous caller still gets that class's 401.
    The flag is read at call time, so tests can flip it.
    """

    def has_permission(self, request: HttpRequest, controller: ControllerBase) -> bool:
        """Return True, or raise ``OrgWebhooksDisabledError`` while the flag is off.

        Raises:
            OrgWebhooksDisabledError: Organization webhooks are off; rendered as a 404.
        """
        if not settings.WEBHOOKS_ORG_ENABLED:
            raise OrgWebhooksDisabledError(str(_("Organization webhooks are not available.")))
        return True

    def has_object_permission(self, request: HttpRequest, controller: ControllerBase, obj: object) -> bool:
        """Object-level check; the feature flag does not depend on the object."""
        return self.has_permission(request, controller)
