"""Signal handlers for event notifications."""

import enum
import typing as t
from datetime import datetime
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from accounts.models import RevelUser
from events.models import Event
from events.utils.frontend_urls import frontend_base_url_for
from notifications.enums import NotificationType
from notifications.service.eligibility import get_eligible_users_for_event_notification
from notifications.service.notification_helpers import (
    format_event_datetime,
    format_event_end,
    get_event_location_for_user,
    notify_event_opened,
)
from notifications.signals import notification_requested

logger = structlog.get_logger(__name__)

# Store previous event state for detecting changes
_event_previous_state: dict[UUID, dict[str, t.Any]] = {}

# Change-diff display names whose values are gated by the event's address_visibility.
# These must be redacted per-user when the recipient cannot see the address.
_ADDRESS_SENSITIVE_FIELDS = {"address", "city"}


# Display labels of the watched fields; evaluated under the recipient's language override.
_FIELD_LABELS = {
    "name": gettext_lazy("Name"),
    "start": gettext_lazy("Start"),
    "end": gettext_lazy("End"),
    "address": gettext_lazy("Address"),
    "city": gettext_lazy("City"),
}


class _Marker(enum.Enum):
    """Language-neutral change-diff values, localized per recipient when the notification is built."""

    CHANGED = "changed"


# A change-diff value: ``None`` means "not set", a datetime is formatted in the event's timezone and the
# recipient's language, a ``_Marker`` is a translatable word. Plain strings pass through.
_DiffValue = str | datetime | _Marker | None


def _render_diff_value(value: _DiffValue, event: Event) -> str:
    """Render a change-diff value for one recipient (call under their ``translation.override``)."""
    if value is None:
        return _("Not set")
    if value is _Marker.CHANGED:
        return _("Changed")
    if isinstance(value, datetime):
        return format_event_datetime(value, event)
    return str(value)


def _handle_event_cancelled(sender: type[Event], instance: Event) -> None:
    """Handle EVENT_CANCELLED notification."""

    def send_cancellation_notifications() -> None:
        frontend_base_url = frontend_base_url_for(instance.organization)
        eligible_users = get_eligible_users_for_event_notification(instance, NotificationType.EVENT_CANCELLED)

        # Format event details in event's timezone
        event_start_formatted = format_event_datetime(instance.start, instance)

        # ``refund_available`` is a required key on EventCancelledContext, so it must always be
        # present. The refund sentence itself is rendered (and translated) by the templates.
        refund_available = instance.requires_ticket

        for user in eligible_users:
            # Check address visibility per user
            event_location, address_url = get_event_location_for_user(instance, user)

            context: dict[str, t.Any] = {
                "event_id": str(instance.id),
                "event_name": instance.name,
                "organization_id": str(instance.organization_id),
                "event_start": instance.start.isoformat() if instance.start else "",
                "event_start_formatted": event_start_formatted,
                "event_location": event_location,
                "event_url": f"{frontend_base_url}/events/{instance.id}",
                "refund_available": refund_available,
            }

            # Add optional fields
            if address_url:
                context["address_url"] = address_url

            # Optional fields, only included when set and visible to this recipient.
            if instance.cancellation_reason and instance.can_user_see_cancellation_reason(user):
                context["cancellation_reason"] = instance.cancellation_reason
            # alternative_event_url may be added by admin in a future enhancement
            if hasattr(instance, "alternative_event_url") and instance.alternative_event_url:
                context["alternative_event_url"] = instance.alternative_event_url

            notification_requested.send(
                sender=sender,
                user=user,
                notification_type=NotificationType.EVENT_CANCELLED,
                context=context,
            )

        logger.info(
            "event_cancelled_notifications_sent",
            event_id=str(instance.id),
            recipient_count=eligible_users.count(),
        )

    transaction.on_commit(send_cancellation_notifications)


def _handle_event_updated(
    sender: type[Event],
    instance: Event,
    changed_fields: list[str],
    old_values: dict[str, _DiffValue],
    new_values: dict[str, _DiffValue],
    editor_id: UUID | None = None,
) -> None:
    """Handle EVENT_UPDATED notification.

    Everything user-facing (dates, "Not set", the fallback message) is built per recipient under their
    own language: this runs in the editor's request, whose language must not leak to the recipients.
    The editor (``editor_id``) is not notified of their own change (#1769).
    """

    def send_update_notifications() -> None:
        frontend_base_url = frontend_base_url_for(instance.organization)
        eligible_users = get_eligible_users_for_event_notification(instance, NotificationType.EVENT_UPDATED)
        if editor_id is not None:
            eligible_users = eligible_users.exclude(pk=editor_id)

        for user in eligible_users:
            with translation.override(user.language):
                _notify_event_updated(sender, instance, user, frontend_base_url, changed_fields, old_values, new_values)

        logger.info(
            "event_updated_notifications_sent",
            event_id=str(instance.id),
            changed_fields=changed_fields,
            recipient_count=eligible_users.count(),
        )

    transaction.on_commit(send_update_notifications)


def _notify_event_updated(
    sender: type[Event],
    instance: Event,
    user: RevelUser,
    frontend_base_url: str,
    changed_fields: list[str],
    old_values: dict[str, _DiffValue],
    new_values: dict[str, _DiffValue],
) -> None:
    """Send one recipient's EVENT_UPDATED notification (caller holds their language override)."""
    event_start_formatted = format_event_datetime(instance.start, instance)
    event_end_formatted = format_event_end(instance) or None
    # Check address visibility per user
    event_location, address_url = get_event_location_for_user(instance, user)

    # Redact address/city from the change diff for users who cannot see the address,
    # mirroring the per-user gating already applied to event_location. address_visibility
    # is independent of event visibility, so the EVENT_UPDATED recipient set can be broader
    # than the set allowed to see the venue — building the diff once outside this loop would
    # leak the (old and new) address to recipients who are not permitted to see it.
    if instance.can_user_see_address(user):
        user_changed_fields = changed_fields
        user_old_values = old_values
        user_new_values = new_values
    else:
        user_changed_fields = [f for f in changed_fields if f not in _ADDRESS_SENSITIVE_FIELDS]
        user_old_values = {k: v for k, v in old_values.items() if k not in _ADDRESS_SENSITIVE_FIELDS}
        user_new_values = {k: v for k, v in new_values.items() if k not in _ADDRESS_SENSITIVE_FIELDS}

    # Build the human-readable summary/message from the per-user (redacted) field set.
    changes_summary = ", ".join(user_changed_fields)
    update_parts = [
        f"{_FIELD_LABELS.get(field, field.capitalize())}: {_render_diff_value(user_old_values.get(field), instance)} → "
        f"{_render_diff_value(user_new_values.get(field), instance)}"
        for field in user_changed_fields
    ]
    update_message = "; ".join(update_parts) if update_parts else _("Event details have been updated.")

    context = {
        "event_id": str(instance.id),
        "event_name": instance.name,
        "organization_id": str(instance.organization_id),
        "event_start_formatted": event_start_formatted,
        "event_location": event_location,
        "event_url": f"{frontend_base_url}/events/{instance.id}",
        "changed_fields": user_changed_fields,
        "old_values": {k: _render_diff_value(v, instance) for k, v in user_old_values.items()},
        "new_values": {k: _render_diff_value(v, instance) for k, v in user_new_values.items()},
        "changes_summary": changes_summary,
        "update_message": update_message,
    }
    if event_end_formatted:
        context["event_end_formatted"] = event_end_formatted
    if address_url:
        context["address_url"] = address_url

    notification_requested.send(
        sender=sender,
        user=user,
        notification_type=NotificationType.EVENT_UPDATED,
        context=context,
    )


#: Instance attribute -> display name of the changes that send "Event Updated".
_WATCHED_FIELDS = {
    "name": "name",
    "start": "start",
    "end": "end",
    "address": "address",
    "city_id": "city",
}

#: Event fields whose edit can send "Event Updated". ``is_open_ended`` changes the ``end`` that attendees see.
EVENT_UPDATE_FIELDS = (*_WATCHED_FIELDS, "is_open_ended")


def _detect_field_changes(
    instance: Event, previous_state: dict[str, t.Any]
) -> tuple[list[str], dict[str, _DiffValue], dict[str, _DiffValue]]:
    """Detect which important fields changed.

    Args:
        instance: The current event instance
        previous_state: Dictionary containing previous field values

    Returns:
        Tuple of (changed_fields list, old_values dict, new_values dict); values are
        language-neutral (see :data:`_DiffValue`) and rendered per recipient
    """
    changed_fields: list[str] = []
    old_values: dict[str, _DiffValue] = {}
    new_values: dict[str, _DiffValue] = {}

    for attr_name, display_name in _WATCHED_FIELDS.items():
        old_val = previous_state.get(attr_name)
        new_val = getattr(instance, attr_name)

        if attr_name == "end":
            # The stored end of an open-ended event is an internal horizon: never show it (#1722).
            # Compare what attendees see (``None`` for open-ended), so a fixed end that is removed is
            # reported and a horizon-only edit stays silent.
            if previous_state.get("is_open_ended"):
                old_val = None
            if instance.is_open_ended:
                new_val = None

        if old_val != new_val:
            changed_fields.append(display_name)

            # Format values for display
            if attr_name in ("start", "end"):
                # ``end`` is None when it is removed (open-ended); the old value stays a datetime.
                new_values[display_name] = new_val
                old_values[display_name] = old_val or None
            elif attr_name == "city_id":
                new_values[display_name] = instance.city.name if instance.city else None
                # We don't have the old city object, so we can't get the name
                old_values[display_name] = _Marker.CHANGED if old_val and instance.city else None
            else:
                new_values[display_name] = str(new_val) if new_val else None
                old_values[display_name] = str(old_val) if old_val else None

    return changed_fields, old_values, new_values


@receiver(pre_save, sender=Event)
def capture_event_state(sender: type[Event], instance: Event, **kwargs: t.Any) -> None:
    """Capture event state before save to detect changes."""
    from events.suppression import is_event_notifications_suppressed

    if is_event_notifications_suppressed():
        return

    if instance.pk:
        try:
            old_instance = Event.objects.get(pk=instance.pk)
            _event_previous_state[instance.pk] = {
                "status": old_instance.status,
                "name": old_instance.name,
                "start": old_instance.start,
                "end": old_instance.end,
                "is_open_ended": old_instance.is_open_ended,
                "address": old_instance.address,
                "city_id": old_instance.city_id,
            }
        except Event.DoesNotExist:
            logger.debug("event_not_found_for_old_state", pk=instance.pk)


@receiver(post_save, sender=Event)
def handle_event_notification(sender: type[Event], instance: Event, created: bool, **kwargs: t.Any) -> None:
    """Send notifications for event status changes and updates.

    Handles:
    - EVENT_OPEN: When event is created as OPEN or status changes to OPEN
    - EVENT_CANCELLED: When event status changes to DELETED
    - EVENT_UPDATED: When important fields change
    """
    from events.suppression import is_event_notifications_suppressed, user_with_event_notifications_suppressed

    if is_event_notifications_suppressed():
        return

    # Get previous state
    previous_state = _event_previous_state.pop(instance.pk, None) if instance.pk else None
    # Read now: the context of the save is gone when the on_commit callbacks run.
    editor_id = user_with_event_notifications_suppressed()

    # Handle EVENT_OPEN
    if instance.status == Event.EventStatus.OPEN:
        update_fields = kwargs.get("update_fields")
        if created or (update_fields and "status" in update_fields):
            transaction.on_commit(lambda: notify_event_opened(instance, exclude_user_id=editor_id))

    # Handle EVENT_CANCELLED and EVENT_UPDATED
    if not created and previous_state:
        # Event was cancelled (status changed to DELETED)
        if previous_state["status"] != Event.EventStatus.CANCELLED and instance.status == Event.EventStatus.CANCELLED:
            _handle_event_cancelled(sender, instance)

        # Event was updated (important fields changed). A draft sends nothing: nobody outside staff knows it
        # yet, and publishing it sends "New Event" (#1769).
        if instance.status not in (Event.EventStatus.CANCELLED, Event.EventStatus.DRAFT):
            changed_fields, old_values, new_values = _detect_field_changes(instance, previous_state)
            if changed_fields:
                _handle_event_updated(sender, instance, changed_fields, old_values, new_values, editor_id)
