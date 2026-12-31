"""Stable enums shared across integrations models, schemas, and services."""

from enum import StrEnum


class IntegrationErrorCode(StrEnum):
    """Machine-readable failure codes. Exposed via OpenAPI; the frontend owns the copy per code.

    Spec §9. Keep values stable — they are a contract with the frontend.
    """

    PROVIDER_UNKNOWN = "provider_unknown"
    PROVIDER_NOT_CONNECTED = "provider_not_connected"
    ALREADY_CONNECTED = "already_connected"
    CONNECTION_PENDING = "connection_pending"
    CONNECTION_REVOKED = "connection_revoked"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_REJECTED = "provider_rejected"
    STATE_INVALID = "state_invalid"
    ACCOUNT_UNKNOWN = "account_unknown"
    WEBHOOK_REGISTRATION_FAILED = "webhook_registration_failed"
    OWNERSHIP_CHANGE_PENDING = "ownership_change_pending"
    # Sync-time codes (spec §9).
    EVENT_PRIVATE = "event_private"
    EVENT_OPEN_ENDED = "event_open_ended"
    EVENT_NO_TICKETS = "event_no_tickets"
    TIER_VARIABLE_PRICE = "tier_variable_price"
    TIER_MEMBERS_ONLY = "tier_members_only"
    TIER_GRANTS_MEMBERSHIP = "tier_grants_membership"
    TIER_REQUIRED_CHECKBOX = "tier_required_checkbox"
    TIER_PURCHASE_RESTRICTED = "tier_purchase_restricted"
    TIER_SEATED = "tier_seated"
    TIER_GROUP = "tier_group"
    TIER_OFFLINE_PAYMENT = "tier_offline_payment"
    TIER_NO_CAPACITY = "tier_no_capacity"
    TIER_CURRENCY_MISMATCH = "tier_currency_mismatch"
    REMOTE_EVENT_MISSING = "remote_event_missing"
    REMOTE_ONLY_TIER = "remote_only_tier"
    UNPUBLISH_REFUSED = "unpublish_refused"
    IMAGE_MISSING = "image_missing"
    PAUSE_FAILED = "pause_failed"
    TIER_NOT_LINKED = "tier_not_linked"
    STRIPE_NOT_CONNECTED = "stripe_not_connected"
    TIER_BELOW_ONLINE_MINIMUM = "tier_below_online_minimum"
    IMPORT_FAILED = "import_failed"
    # An event that cannot be on sale outside, and what became of a running sale.
    EVENT_HIDDEN = "event_hidden"
    EVENT_CLOSED = "event_closed"
    EVENT_CANCELLED = "event_cancelled"
    EVENT_QUESTIONNAIRE = "event_questionnaire"
    EVENT_REQUIRED_CHECKBOX = "event_required_checkbox"
    SALE_STOPPED = "sale_stopped"
    SALE_STOP_FAILED = "sale_stop_failed"
