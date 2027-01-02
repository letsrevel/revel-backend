"""Receivers for Event: the default tier, the status capture and the follower notifications."""

import typing as t

import structlog
from django.db import transaction
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from events.models import (
    DEFAULT_TICKET_TIER_NAME,
    Event,
    OrganizationMilestone,
    SeriesPassTierLink,
    TicketTier,
)
from events.service import (
    day_membership_service,
    held_pass_dates,
    platform_fee_record_service,
)
from events.service.follow_service import get_followers_for_new_event_notification
from events.utils import format_event_datetime
from events.utils.frontend_urls import frontend_base_url_for
from notifications.enums import NotificationType
from notifications.service.eligibility import BatchParticipationChecker
from notifications.signals import notification_requested

# The logger name of the module before the split, so the log names stay the same.
logger = structlog.get_logger("events.signals")

# "No status was read" (a new event), as against ``None`` (the row is gone).
_MISSING: t.Final = object()


@receiver(post_save, sender=Event)
def handle_event_save(sender: type[Event], instance: Event, created: bool, **kwargs: t.Any) -> None:
    """Handle event creation and updates."""
    from events.suppression import is_default_tier_creation_suppressed, suppress_check_in_window_rules

    if is_default_tier_creation_suppressed():
        return

    # Create the default ticket tier if needed. Sales start paused: the organizer opens them (#1766).
    if instance.requires_ticket and not TicketTier.objects.filter(event=instance).exists():
        # The tier takes the event window as it is: an old empty one must not fail the save of the event (#1996).
        with suppress_check_in_window_rules():
            TicketTier.objects.create(event=instance, name=DEFAULT_TICKET_TIER_NAME, sales_paused=True)


@receiver(pre_delete, sender=Event)
def revoke_day_memberships_on_event_delete(sender: type[Event], instance: Event, **kwargs: t.Any) -> None:
    """Deleting an event that has not started leaves no live future day memberships (records survive, #1320)."""
    day_membership_service.revoke_for_deleted_event(instance)


@receiver(pre_delete, sender=Event)
def keep_event_end_on_sale_records(sender: type[Event], instance: Event, **kwargs: t.Any) -> None:
    """The sale records of a deleted event keep its last end, also when a series or an organization goes (#2099)."""
    platform_fee_record_service.keep_event_end(instance)


@receiver(pre_delete, sender=SeriesPassTierLink)
def keep_event_end_on_held_passes(
    sender: type[SeriesPassTierLink], instance: SeriesPassTierLink, **kwargs: t.Any
) -> None:
    """The held passes keep the end of a covered event whose link goes, with the event, the tier or alone (#2100)."""
    held_pass_dates.store_end_of_removed_link(instance)


@receiver(pre_save, sender=Event)
def capture_event_old_status(sender: type[Event], instance: Event, **kwargs: t.Any) -> None:
    """Capture the old status value before save for change detection in post_save.

    This allows us to reliably detect when an event's status changes to OPEN,
    regardless of whether save() is called with or without update_fields.
    """
    from events.suppression import is_event_notifications_suppressed

    # The one status read of a save, shared with ``capture_first_publish_candidate`` (this receiver runs first).
    # Under suppression nothing is read here: the milestone ignores suppression and reads for itself if it needs to.
    instance._db_status = _MISSING  # type: ignore[attr-defined]
    if is_event_notifications_suppressed():
        return

    if instance.pk and not instance._state.adding:
        instance._db_status = Event.objects.filter(pk=instance.pk).values_list("status", flat=True).first()  # type: ignore[attr-defined]

    # A missing row (deleted between check and fetch, a race condition) leaves ``None``: skip silently.
    db_status = instance._db_status  # type: ignore[attr-defined]
    if db_status is not _MISSING and db_status is not None and db_status != instance.status:
        instance._old_status = db_status  # type: ignore[attr-defined]


@receiver(pre_save, sender=Event)
def capture_first_publish_candidate(
    sender: type[Event],
    instance: Event,
    update_fields: t.Iterable[str] | None = None,
    raw: bool = False,
    **kwargs: t.Any,
) -> None:
    """Flag a save that moves an event to OPEN, for the first-event-published milestone.

    This does not use ``suppress_event_notifications``: the milestone is a fact, and it holds for events that
    recurrence creates too. The old status is read only for an existing event that is saved as OPEN.
    """
    instance._first_publish_candidate = False  # type: ignore[attr-defined]
    if raw:  # fixture load
        return
    if instance.status != Event.EventStatus.OPEN or (update_fields is not None and "status" not in update_fields):
        return
    if instance._state.adding:
        instance._first_publish_candidate = True  # type: ignore[attr-defined]
        return
    old_status = getattr(instance, "_db_status", _MISSING)
    if old_status is _MISSING:  # ``capture_event_old_status`` did not run for this save
        old_status = Event.objects.filter(pk=instance.pk).values_list("status", flat=True).first()
    instance._first_publish_candidate = old_status is not None and old_status != Event.EventStatus.OPEN  # type: ignore[attr-defined]


@receiver(post_save, sender=Event)
def handle_first_event_published(sender: type[Event], instance: Event, raw: bool = False, **kwargs: t.Any) -> None:
    """Record the first-event-published milestone and emit the operator event once per organization."""
    if raw or not getattr(instance, "_first_publish_candidate", False):
        return
    instance._first_publish_candidate = False  # type: ignore[attr-defined]
    if not OrganizationMilestone.record(instance.organization, OrganizationMilestone.Kind.FIRST_EVENT_PUBLISHED):
        return
    from webhooks.service.operator_events import emit_first_event_published  # webhooks imports events models

    emit_first_event_published(instance)


def _should_notify_followers_for_event(event: Event, created: bool) -> bool:
    """Check if followers should be notified for this event status change.

    Returns True only when a PUBLIC event transitions to OPEN status (either on
    creation or via update). Non-public events are only visible to members, staff,
    or explicitly invited users — not general followers.
    """
    if event.status != Event.EventStatus.OPEN:
        return False

    # Only PUBLIC events notify followers. UNLISTED, PRIVATE, MEMBERS_ONLY,
    # STAFF_ONLY do not — the org decides explicitly who to share with.
    if event.visibility != Event.Visibility.PUBLIC:
        return False

    if created:
        return True

    # For existing events, check if status actually changed to OPEN
    old_status = getattr(event, "_old_status", None)
    return old_status is not None and old_status != Event.EventStatus.OPEN


@receiver(post_save, sender=Event)
def handle_event_opened_notify_followers(sender: type[Event], instance: Event, created: bool, **kwargs: t.Any) -> None:
    """Notify followers when an event becomes OPEN.

    Sends notifications to:
    - Organization followers who have notify_new_events enabled
    - Event series followers (if event belongs to a series) who have notify_new_events enabled

    Series followers are prioritized - if a user follows both the org and series,
    they receive the series notification only.
    """
    from events.suppression import is_event_notifications_suppressed

    if is_event_notifications_suppressed():
        return

    if not _should_notify_followers_for_event(instance, created):
        return

    organization = instance.organization
    if not organization:
        return

    def send_follower_notifications() -> None:
        frontend_base_url = frontend_base_url_for(organization)
        event_series = instance.event_series
        # One batched visibility checker for all followers (no per-follower queries)
        checker = BatchParticipationChecker(instance)
        full_address = instance.full_address()

        for user, notification_type in get_followers_for_new_event_notification(organization, event_series):
            # Address (and city) only for followers allowed to see it
            visible_location = full_address if checker.can_see_address(user.id) else ""
            context: dict[str, t.Any] = {
                "organization_id": str(organization.id),
                "organization_name": organization.name,
                "event_id": str(instance.id),
                "event_name": instance.name,
                "event_description": instance.description or "",
                "event_start": instance.start.isoformat() if instance.start else "",
                "event_start_formatted": format_event_datetime(instance.start, instance),
                "event_location": visible_location,
                "event_url": f"{frontend_base_url}/events/{instance.id}",
            }

            if notification_type == NotificationType.NEW_EVENT_FROM_FOLLOWED_SERIES and event_series:
                context["event_series_id"] = str(event_series.id)
                context["event_series_name"] = event_series.name

            notification_requested.send(
                sender=sender,
                user=user,
                notification_type=notification_type,
                context=context,
            )

        logger.info(
            "follower_notifications_sent_for_event",
            event_id=str(instance.id),
            organization_id=str(organization.id),
        )

    transaction.on_commit(send_follower_notifications)
