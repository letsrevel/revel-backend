"""Context schemas for organization webhook notifications (re-exported by ``notifications.context_schemas``).

Never put credentials or a full URL in these contexts: ``target_hint`` is the only target detail.
"""

import typing as t

from notifications.context_base import BaseNotificationContext


class WebhookDestinationChangedContext(BaseNotificationContext):
    """Context for WEBHOOK_DESTINATION_CHANGED (to the org owner, #1682)."""

    organization_id: str
    organization_name: str
    destination_name: str
    provider_label: str  # "Slack", "Discord", ...
    target_hint: str  # short non-secret hint of the target, never the URL
    action: str  # "created", "target_changed" or "secret_rotated"
    action_url: str  # the webhook settings page in the platform admin


class WebhookDestinationDisabledContext(BaseNotificationContext):
    """Context for WEBHOOK_DESTINATION_DISABLED (to the org owner, #1682)."""

    organization_id: str
    organization_name: str
    destination_name: str
    provider_label: str
    reason_code: t.Literal["gone", "failing", "other", "ownership_transfer"]  # the template turns it into a sentence
    action_url: str  # the webhook settings page in the platform admin
