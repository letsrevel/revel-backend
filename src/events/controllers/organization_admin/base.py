from django.db.models import QuerySet

from common.controllers import UserAwareController
from events import models
from events.controllers.permissions import OrganizationPermission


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

    def has_org_permission(self, organization: models.Organization, action: models.PermissionKey) -> bool:
        """Whether the requester holds ``action`` in ``organization`` (the check of :class:`OrganizationPermission`)."""
        permission = OrganizationPermission(action)
        return permission.has_object_permission(self.context.request, self, organization)  # type: ignore[union-attr, arg-type]

    def require_org_permission(self, organization: models.Organization, action: models.PermissionKey) -> None:
        """Raise the standard 403 unless the requester holds ``action`` in ``organization``.

        For a right that depends on the data, so a route-level ``permissions=`` list cannot state it.
        """
        if not self.has_org_permission(organization, action):
            self.permission_denied(OrganizationPermission(action))
