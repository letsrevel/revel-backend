from uuid import UUID

from django.db.models import QuerySet

from common.controllers import UserAwareController
from events import models
from events.controllers.permissions import OrganizationPermission
from events.service import member_register_subscriptions


class OrganizationAdminBaseController(UserAwareController):
    """Base controller for organization admin endpoints.

    Provides common methods for retrieving organization querysets and instances.
    Subclasses should be decorated with @api_controller to register routes.
    """

    def get_queryset(self) -> QuerySet[models.Organization]:
        """Get the queryset based on the user."""
        return models.Organization.objects.for_user(self.user())

    def get_one(self, slug: str) -> models.Organization:
        """Get one organization."""
        return self.get_object_or_exception(self.get_queryset(), slug=slug)  # type: ignore[no-any-return]

    def require_org_permission(self, organization: models.Organization, action: models.PermissionKey) -> None:
        """Raise the standard 403 unless the requester holds ``action`` in ``organization``.

        For a right that depends on the data, so a route-level ``permissions=`` list cannot state it.
        """
        permission = OrganizationPermission(action)
        if not permission.has_object_permission(self.context.request, self, organization):  # type: ignore[union-attr, arg-type]
            self.permission_denied(permission)

    def require_subscription_authority(self, organization: models.Organization, *record_ids: UUID) -> None:
        """Require ``manage_subscriptions`` when the action touches a live subscription that came from a register entry.

        Staff actions that cancel or move such a subscription (or its payments) need it in addition to the
        route's own permission (#1874).
        """
        if member_register_subscriptions.touches_live_register_subscription(*record_ids):
            self.require_org_permission(organization, "manage_subscriptions")
