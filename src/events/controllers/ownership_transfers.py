"""Public and recipient ownership transfer endpoints (#1668).

Session-only where a login is needed: the controller is deliberately absent from the app-token allow-list.
Every route answers 404 while ``FEATURE_ORGANIZATION_TRANSFER`` is off.
"""

from uuid import UUID

from ninja_extra import route

from accounts.schema import LoginRateLimitSchema
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.controllers import UserAwareController
from common.permissions import NotImpersonated
from common.schema import ErrorDetail
from common.throttling import AnonDefaultThrottle, UserDefaultThrottle, WriteThrottle
from events import models, schema
from events.service.organization_service import ownership_transfer_flow as flow

# 403: the API-wide ErrorDetail (``code`` only if the owner changed mid-request).
# 429: password or TOTP lock, or the throttle.
ERRORS = {400: schema.OwnershipTransferErrorSchema, 403: ErrorDetail, 429: LoginRateLimitSchema}


@api_controller("/ownership-transfers", auth=I18nJWTAuth(), tags=["Ownership Transfers"])
class OwnershipTransfersController(UserAwareController):
    """Confirm, preview, accept and cancel an ownership transfer from its links."""

    @route.post(
        "/confirm",
        url_name="confirm_ownership_transfer",
        response={200: schema.OwnershipTransferSchema, **ERRORS},
        auth=None,
        throttle=WriteThrottle(),
    )
    def confirm_transfer(self, payload: schema.OwnershipTransferTokenSchema) -> models.OrganizationOwnershipTransfer:
        """Confirm a transfer from the owner's link. The offer then goes to the recipient.

        **Error Cases:**
        - 400: `invalid_token`, the link is not valid any more
        - 404: The feature is off
        """
        return flow.confirm_transfer(payload.token)

    @route.post(
        "/offer",
        url_name="preview_ownership_transfer_offer",
        response={200: schema.OwnershipTransferOfferSchema, **ERRORS},
        auth=None,
        throttle=[AnonDefaultThrottle(), UserDefaultThrottle()],
    )
    def preview_offer(self, payload: schema.OwnershipTransferTokenSchema) -> models.OrganizationOwnershipTransfer:
        """Show what an offer link is for. The link stays valid.

        **Error Cases:**
        - 400: `invalid_token`, the link is not valid any more
        - 404: The feature is off
        """
        return flow.preview_offer(payload.token)

    @route.post(
        "/accept",
        url_name="accept_ownership_transfer",
        response={200: schema.OwnershipTransferSchema, **ERRORS},
        permissions=[NotImpersonated],
        throttle=WriteThrottle(),
    )
    def accept_transfer(self, payload: schema.OwnershipTransferAcceptSchema) -> models.OrganizationOwnershipTransfer:
        """Accept an offer. The transfer completes after the cooling-off period.

        **Error Cases:**
        - 400: A check failed. The `code` tells which (`email_mismatch`, `cannot_own`, `invalid_token`, ...)
        - 403: The session is impersonated
        - 404: The feature is off
        - 429: Too many wrong two-factor codes
        """
        return flow.accept_offer(
            self.user(),
            payload.token,
            otp=payload.otp,
            acknowledge=payload.acknowledge,
            disconnect_integrations=payload.disconnect_integrations,
        )

    @route.post(
        "/cancel",
        url_name="cancel_ownership_transfer_by_token",
        response={204: None, **ERRORS},
        auth=None,
        throttle=WriteThrottle(),
    )
    def cancel_by_token(self, payload: schema.OwnershipTransferTokenSchema) -> tuple[int, None]:
        """Cancel a transfer from a notice link, or decline it from the offer link.

        **Error Cases:**
        - 400: `invalid_token`, the link is not valid any more
        - 404: The feature is off
        """
        flow.cancel_by_token(payload.token)
        return 204, None

    @route.get(
        "/mine",
        url_name="list_my_ownership_transfers",
        response=list[schema.OwnershipTransferSchema],
        throttle=UserDefaultThrottle(),
    )
    def list_mine(self) -> list[models.OrganizationOwnershipTransfer]:
        """List the transfers offered to, or accepted by, the caller.

        **Error Cases:**
        - 404: The feature is off
        """
        return list(flow.list_incoming(self.user()))

    @route.post(
        "/{transfer_id}/cancel",
        url_name="cancel_ownership_transfer_by_recipient",
        response={204: None, **ERRORS},
        permissions=[NotImpersonated],
        throttle=WriteThrottle(),
    )
    def cancel_by_recipient(self, transfer_id: UUID) -> tuple[int, None]:
        """Decline an offer, or cancel during the cooling-off period.

        **Error Cases:**
        - 403: The session is impersonated
        - 404: The feature is off, or the transfer is not the caller's
        """
        flow.cancel_by_recipient(self.user(), transfer_id)
        return 204, None
