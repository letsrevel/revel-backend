"""Erase a deleted user's personal data from outbound event payloads (GDPR Art. 17)."""

from collections.abc import Iterable
from uuid import UUID

import structlog
from django.db.models import Q

from webhooks.catalog import CATALOG
from webhooks.models import OutboundEvent

logger = structlog.get_logger(__name__)

# Payload keys that name a user: an id, or an email of the user (as subject, referrer or owner).
_ID_KEYS = ("user_id", "referrer_id", "owner_id")
_EMAIL_KEYS = ("email", "referrer_email", "owner_email")


def redact_user_payloads(user_id: UUID, emails: Iterable[str]) -> int:
    """Remove the PII and internal fields of every outbound event that names the user.

    Return the number of events changed.

    An event names the user when its payload ``user_id``, ``referrer_id`` or ``owner_id`` is the user's id
    (a referrer or an organization owner is named in another user's event), or when one of its email keys
    equals one of the user's addresses (case-insensitive). The id match covers an address that changed
    without an ``EmailChange`` row (an admin edit); the email match covers referral applicants (the caller
    adds the addresses of the user's referral applications, linked or not).
    Every PII and internal field of such an event is removed, so an undelivered event renders without it.
    Deliveries store no rendered text, so the payload is the only copy.

    Args:
        user_id: The id of the erased user.
        emails: The user's current and earlier addresses, read before the account was erased. Blanks are ignored.
    """
    match = Q()
    for key in _ID_KEYS:
        match |= Q(**{f"payload__{key}": str(user_id)})
    for email in {e.lower() for e in emails if e}:
        for key in _EMAIL_KEYS:
            match |= Q(**{f"payload__{key}__iexact": email})
    pii_types = [name for name, spec in CATALOG.items() if spec.pii_fields or spec.internal_fields]
    changed = 0
    for event in OutboundEvent.objects.filter(match, type__in=pii_types).only("id", "type", "payload"):
        spec = CATALOG[event.type]
        pii = spec.pii_fields | spec.internal_fields
        redacted = {key: value for key, value in event.payload.items() if key not in pii}
        OutboundEvent.objects.filter(pk=event.pk).update(payload=redacted)
        changed += 1
    logger.info("webhooks_payloads_redacted", user_id=str(user_id), events=changed)
    return changed
