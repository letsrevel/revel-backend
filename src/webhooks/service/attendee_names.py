"""Attendee name sharing: the objection of a user and the per-organization exposure check."""

from uuid import UUID

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounts.models import RevelUser
from common.utils import get_or_create_with_race_protection
from webhooks import catalog
from webhooks.attendee_names import attendee_names_terms_current
from webhooks.models import AttendeeNameObjection, Destination


def is_sharing_names(user: RevelUser) -> bool:
    """Return True when the user has not objected to organizations receiving their name."""
    return not AttendeeNameObjection.objects.filter(user=user).exists()


def set_sharing_names(user: RevelUser, shared: bool) -> bool:
    """Record the choice of the user: no row means shared, a row means objection (GDPR Art. 21). Return ``shared``."""
    if shared:
        AttendeeNameObjection.objects.filter(user=user).delete()
    else:
        get_or_create_with_race_protection(AttendeeNameObjection, Q(user=user), {"user": user})
    return shared


def _name_bearing_types() -> list[str]:
    """Return the organization event types whose payload can hold an attendee name."""
    return [
        spec.type
        for spec in catalog.CATALOG.values()
        if Destination.Scope.ORGANIZATION in spec.scopes and "attendee_name" in spec.pii_fields
    ]


def organization_shares_attendee_names(organization_id: UUID | str) -> bool:
    """Return True when the organization can receive attendee names, so the attendee notice must show.

    All of these must hold: organization webhooks are on, the attendee notice is live, and an enabled
    destination of the organization has names turned on (with the current terms version) and subscribes to a
    type that can carry a name.
    """
    if not settings.WEBHOOKS_ORG_ENABLED or settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE is None:
        return False
    return Destination.objects.filter(
        scope=Destination.Scope.ORGANIZATION,
        organization_id=organization_id,
        enabled=True,
        include_pii=True,
        attendee_names_enabled_at__isnull=False,
        attendee_names_terms_version=settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION,
        event_types__overlap=_name_bearing_types(),
    ).exists()


def counts_for_notice(destination: Destination) -> bool:
    """Return True when the destination makes the attendee notice show (the python twin of the notice query)."""
    return (
        destination.enabled
        and destination.include_pii
        and destination.attendee_names_enabled_at is not None
        and attendee_names_terms_current(destination)
        and bool(set(destination.event_types) & set(_name_bearing_types()))
    )


def restamp_if_notice_starts(destination: Destination, counted_before: bool) -> list[str]:
    """Restart the name window when the destination starts to count for the attendee notice.

    The notice is shown only while a destination counts. Attendees who registered while it did not count saw
    no notice, so their names must not go out later. Return the changed field names.
    """
    if counted_before or not counts_for_notice(destination):
        return []
    destination.attendee_names_enabled_at = timezone.now()
    return ["attendee_names_enabled_at"]
