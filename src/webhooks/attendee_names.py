"""The gate for attendee names in organization webhooks.

The catalog imports this module, so it must not import from ``webhooks.service`` or ``webhooks.catalog``.
"""

import datetime
import typing as t

from django.conf import settings

from webhooks.models import AttendeeNameObjection, Destination


def _registered_at(payload: t.Mapping[str, t.Any]) -> datetime.datetime | None:
    """Return the aware ``registered_at`` of a payload, or None when it is missing or not an aware datetime."""
    raw = payload.get("registered_at")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def attendee_names_terms_current(destination: Destination) -> bool:
    """Return True when the destination accepted the current attendee names terms version."""
    return destination.attendee_names_terms_version == settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION


def may_share_attendee_name(destination: Destination, payload: t.Mapping[str, t.Any]) -> bool:
    """Return True when the attendee name of the event may go to the organization destination.

    Legal reason: an organization may receive a name only after the attendees were told about it and the
    organization accepted the current terms (a version bump pauses names until it accepts again). So the name
    goes only for a registration made at or after the later of the date the organization turned names on and the
    date the attendee notice went live (no back-fill of people who registered earlier). A user who objected
    (GDPR Art. 21) never has the name sent.

    All of these must hold:
        - ``WEBHOOKS_ORG_ENABLED`` is on and ``WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE`` is set.
        - The destination is an organization destination with ``include_pii`` and ``attendee_names_enabled_at``,
          and its ``attendee_names_terms_version`` is the current ``WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION``.
        - The payload has an aware ``registered_at`` at or after both dates.
        - The payload has a ``user_id`` and that user has no ``AttendeeNameObjection``.
    """
    notice_since = settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE
    enabled_at = destination.attendee_names_enabled_at
    if not settings.WEBHOOKS_ORG_ENABLED or notice_since is None or enabled_at is None:
        return False
    if destination.scope != Destination.Scope.ORGANIZATION or not destination.include_pii:
        return False
    if not attendee_names_terms_current(destination):
        return False
    registered_at = _registered_at(payload)
    if registered_at is None or registered_at < max(enabled_at, notice_since):
        return False
    user_id = payload.get("user_id")
    if not user_id:
        return False
    return not AttendeeNameObjection.objects.filter(user_id=user_id).exists()
