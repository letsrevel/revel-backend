"""Tell the organization owner about changes to an organization webhook destination (#1682).

The owner is the only recipient: a destination receives the organization's event data, so a new or
re-targeted one is a security-relevant change. The context carries ``target_hint`` only, never the
credentials or the full URL. Dispatch happens after commit, and a failed dispatch is only logged.
"""

import typing as t

import structlog

from accounts.models import RevelUser
from common.models import SiteSettings
from common.utils import on_commit_independent
from notifications.enums import NotificationType
from webhooks.models import Destination

logger = structlog.get_logger(__name__)

ACTION_CREATED = "created"
ACTION_TARGET_CHANGED = "target_changed"
ACTION_SECRET_ROTATED = "secret_rotated"
REASON_OWNERSHIP_TRANSFER = "disabled after an ownership transfer"


def _settings_url(slug: str) -> str:
    """Link to the webhook settings page, always on the platform origin."""
    return f"{SiteSettings.get_solo().frontend_base_url.rstrip('/')}/org/{slug}/admin/webhooks"


def disabled_reason_code(reason: str) -> str:
    """Map an internal disable reason to a stable code. The templates translate it per recipient."""
    if reason.startswith("gone"):
        return "gone"
    if reason.startswith("failing"):
        return "failing"
    if reason == REASON_OWNERSHIP_TRANSFER:
        return "ownership_transfer"
    return "other"


def _notify_owner(destination: Destination, notification_type: NotificationType, extra: dict[str, t.Any]) -> None:
    """Queue the owner notification for after the surrounding transaction commits."""
    organization = destination.organization
    if organization is None:  # Operator destinations have no owner to tell.
        return
    url = _settings_url(organization.slug)
    context: dict[str, t.Any] = {
        "organization_id": str(organization.pk),
        "organization_name": organization.name,
        "destination_name": destination.name,
        "provider_label": destination.get_provider_display(),
        "action_url": url,
        "frontend_url": url,
        **extra,
    }
    organization_id = organization.pk

    def send() -> None:
        from notifications.service.notification_helpers import notify_org_staff

        # Read the owner after commit, not from the instance the request loaded: a transfer may have committed since.
        owner = (
            RevelUser.objects.select_related("notification_preferences")
            .filter(owned_organizations__pk=organization_id)
            .first()
        )
        if owner is None:  # The organization was deleted meanwhile: nobody to tell.
            logger.info("webhooks_owner_notification_skipped", organization_id=str(organization_id))
            return
        notify_org_staff(
            organization_id=organization_id,
            notification_type=notification_type,
            context=context,
            sender=Destination,
            recipients=[owner],
        )

    # A failed notice must not fail a saved change, nor stop disable_destination before it skips deliveries.
    on_commit_independent(send, "webhooks_owner_notification_failed", organization_id=str(organization_id))


def notify_destination_changed(destination: Destination, action: str) -> None:
    """Tell the owner a destination was created, got a new target, or got a new signing secret.

    ``action`` is ``created``, ``target_changed`` or ``secret_rotated``.
    """
    _notify_owner(
        destination,
        NotificationType.WEBHOOK_DESTINATION_CHANGED,
        {"target_hint": destination.target_hint, "action": action},
    )


def notify_destination_disabled(destination: Destination, reason: str) -> None:
    """Tell the owner the engine disabled the destination. ``reason`` is the internal reason."""
    _notify_owner(
        destination, NotificationType.WEBHOOK_DESTINATION_DISABLED, {"reason_code": disabled_reason_code(reason)}
    )
