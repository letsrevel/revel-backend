import datetime

from decouple import config
from django.core.exceptions import ImproperlyConfigured


def aware_datetime_or_none(value: str) -> datetime.datetime | None:
    """Parse an ISO-8601 string with a UTC offset. Return None for an empty string."""
    if not value.strip():
        return None
    parsed = datetime.datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ImproperlyConfigured("WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE must be ISO-8601 with a UTC offset.")
    return parsed


# Celery queue that every webhooks.* task is routed to.
WEBHOOKS_QUEUE: str = config("WEBHOOKS_QUEUE", default="celery")
# Days an outbound event (and its deliveries) is kept, whatever its status, before the retention sweep deletes it.
# The sweep uses at least 8 days (webhooks.service.retention.MIN_RETENTION_DAYS).
WEBHOOK_DELIVERY_RETENTION_DAYS: int = config("WEBHOOK_DELIVERY_RETENTION_DAYS", default=30, cast=int)
# Maximum number of webhook destinations one organization can create.
WEBHOOKS_MAX_DESTINATIONS_PER_ORG: int = config("WEBHOOKS_MAX_DESTINATIONS_PER_ORG", default=10, cast=int)
# Whether the generic (customer-supplied URL) provider is offered.
WEBHOOKS_GENERIC_ENABLED: bool = config("WEBHOOKS_GENERIC_ENABLED", default=False, cast=bool)
# Whether operator destinations may target private or loopback addresses (local development only).
WEBHOOKS_ALLOW_PRIVATE_TARGETS: bool = config("WEBHOOKS_ALLOW_PRIVATE_TARGETS", default=False, cast=bool)
# Organization destinations get nothing while this is off (no fan-out, no deliveries).
WEBHOOKS_ORG_ENABLED: bool = config("WEBHOOKS_ORG_ENABLED", default=False, cast=bool)
# Attendee names are off while this is unset. Set it (ISO-8601 with offset) when the attendee notice is live.
# Names go only for registrations at or after it.
WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE: datetime.datetime | None = config(
    "WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE", default="", cast=aware_datetime_or_none
)
# The organizer-terms version an organization must accept to turn on attendee names.
# Bump it when the terms text changes.
WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION: str = config("WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION", default="2026-12")
