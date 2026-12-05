"""Org-admin ownership transfer endpoints (#1668): the owner starts, reads and cancels a transfer.

Owner-only, refused in an impersonated session, and 404 while ``FEATURE_ORGANIZATION_TRANSFER`` is off.
Session-only: the controller is deliberately absent from the app-token allow-list.
"""

from ninja_extra import route

from accounts.schema import LoginRateLimitSchema
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.permissions import NotImpersonated
from common.schema import ErrorDetail
from common.throttling import UserDefaultThrottle, WriteThrottle
from events import models, schema
from events.controllers.permissions import IsOrganizationOwner
from events.service.organization_service import ownership_transfer_flow as flow

from .base import OrganizationAdminBaseController

# 403: the API-wide ErrorDetail (``code`` only if the owner changed mid-request).
# 429: password or TOTP lock, or the throttle.
ERRORS = {400: schema.OwnershipTransferErrorSchema, 403: ErrorDetail, 429: LoginRateLimitSchema}


@api_controller(
    "/organization-admin/{slug}/ownership-transfer",
    auth=I18nJWTAuth(),
    tags=["Organization Admin - Ownership Transfer"],
    throttle=UserDefaultThrottle(),
    permissions=[IsOrganizationOwner(), NotImpersonated],
)
class OrganizationAdminOwnershipTransferController(OrganizationAdminBaseController):
    """Start, inspect and cancel the ownership transfer of an organization."""

    @route.post(
        "",
        url_name="start_ownership_transfer",
        response={201: schema.OwnershipTransferSchema, **ERRORS},
        throttle=WriteThrottle(),
    )
    def start_transfer(
        self, slug: str, payload: schema.OwnershipTransferStartSchema
    ) -> tuple[int, models.OrganizationOwnershipTransfer]:
        """Start a transfer. A link goes to the owner's own address to confirm it.

        **Error Cases:**
        - 400: A check failed. The `code` tells which (`email_mismatch`, `already_open`, `invalid_otp`, ...)
        - 403: The caller is not the owner, or the session is impersonated
        - 404: The feature is off
        - 429: Too many wrong passwords or codes
        """
        return 201, flow.start_transfer(
            self.user(),
            self.get_one(slug),
            recipient_email=payload.recipient_email,
            recipient_email_confirm=payload.recipient_email_confirm,
            previous_owner_role=payload.previous_owner_role,
            password=payload.password,
            otp=payload.otp,
            acknowledge=payload.acknowledge,
        )

    @route.get(
        "",
        url_name="get_ownership_transfer",
        response={200: schema.OwnershipTransferSchema, **ERRORS},
    )
    def get_transfer(self, slug: str) -> models.OrganizationOwnershipTransfer:
        """Get the open transfer of the organization.

        **Error Cases:**
        - 404: The feature is off, or there is no open transfer
        """
        return flow.get_open_transfer(self.get_one(slug))

    @route.delete(
        "",
        url_name="cancel_ownership_transfer",
        response={204: None, **ERRORS},
        throttle=WriteThrottle(),
    )
    def cancel_transfer(self, slug: str) -> tuple[int, None]:
        """Cancel the open transfer of the organization.

        **Error Cases:**
        - 404: The feature is off, or there is no open transfer
        """
        flow.cancel_by_owner(self.user(), self.get_one(slug))
        return 204, None
