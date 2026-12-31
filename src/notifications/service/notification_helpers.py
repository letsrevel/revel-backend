"""Helper functions for sending notifications.

This module contains high-level notification helper functions that can be called
from signal handlers or other parts of the application.
"""

import typing as t
from uuid import UUID

import structlog
from django.contrib.auth.models import AnonymousUser
from django.db import transaction

from accounts.models import RevelUser
from events.models import Event, EventSeries
from events.utils import format_event_datetime, format_event_end, get_event_timezone
from events.utils.frontend_urls import frontend_base_url_for
from events.utils.membership_access import visible_member_user_ids
from notifications.enums import NotificationType
from notifications.service.dispatcher import NotificationData, bulk_create_notifications
from notifications.service.eligibility import (
    BatchParticipationChecker,
    get_eligible_users_for_event_notification,
    get_staff_for_notification,
)
from notifications.service.preferences import get_or_create_preferences

logger = structlog.get_logger(__name__)

# Re-export for backward compatibility with existing imports
__all__ = ["format_event_datetime", "format_event_end", "get_event_timezone"]


def get_event_location_for_user(event: Event, user: RevelUser | AnonymousUser) -> tuple[str, str]:
    """Get event location info respecting address visibility for the user.

    Args:
        event: Event to get location for.
        user: User to check visibility for.

    Returns:
        Tuple of (event_location, address_url). Both may be empty strings
        if user cannot see the address.
    """
    if event.can_user_see_address(user):
        return event.full_address(), event.location_maps_url or ""
    return "", ""


def one_line(text: str) -> str:
    """Typed text on one line: a newline must not start a new row in the Markdown or text templates."""
    return " ".join(text.split())


def notify_org_staff(
    *,
    organization_id: UUID,
    notification_type: NotificationType,
    context: t.Mapping[str, t.Any],
    sender: t.Any,
    recipients: t.Sequence[RevelUser] | None = None,
    event_id: UUID | None = None,
    event_ids: t.Collection[UUID] = (),
) -> int:
    """Fan a notification out to the org staff/owners who have that type enabled.

    Replaces the fan-out block that every staff-facing notification used to
    repeat: resolve the eligible staff, skip anyone who disabled the type in
    their ``NotificationPreference``, and fire ``notification_requested`` for
    the rest.

    Args:
        organization_id: Organization whose staff/owners should be notified.
        notification_type: The notification type being sent; also selects the
            permission required to receive it and gates each recipient's
            preference.
        context: Notification context, sent as-is to every recipient.
        sender: Signal ``sender`` — a model class or the calling function.
            Only used for logging, so callers pass whatever identifies them.
        recipients: Pre-materialised staff list to reuse instead of querying.
            Pass it when notifying the same staff repeatedly in a loop (batch
            paths) so the query is not repeated per iteration.
        event_id: The event the notification is about. When given, event-level
            permission overrides decide who receives it (#1913). Ignored when
            ``recipients`` is passed: build that list with the same ``event_id``.
        event_ids: The events a notification about several events covers; a staff
            member needs the permission on every one of them. Ignored like ``event_id``.

    Returns:
        Number of staff members notified.
    """
    from notifications.signals import notification_requested

    staff_and_owners = (
        recipients
        if recipients is not None
        else get_staff_for_notification(organization_id, notification_type, event_id=event_id, event_ids=event_ids)
    )

    notified = 0
    for staff_user in staff_and_owners:
        if get_or_create_preferences(staff_user).is_notification_type_enabled(notification_type):
            notification_requested.send(
                sender=sender,
                user=staff_user,
                notification_type=notification_type,
                context=context,
            )
            notified += 1
    return notified


def notify_event_opened(event: Event, *, exclude_user_id: UUID | None = None) -> int:
    """Send notifications when an event is opened.

    Uses bulk notification creation for efficiency:
    - Single bulk INSERT for all notifications
    - Single batch dispatch task

    Args:
        event: Event instance or event ID
        exclude_user_id: The user who opened the event; they get no "New Event" for it (#1769).

    Returns:
        Number of notifications sent
    """
    from notifications.tasks import dispatch_notifications_batch

    # Get all eligible users for notification
    eligible = get_eligible_users_for_event_notification(event, NotificationType.EVENT_OPEN)
    if exclude_user_id is not None:
        eligible = eligible.exclude(pk=exclude_user_id)
    eligible_users = list(eligible)

    if not eligible_users:
        logger.info(
            "event_open_notifications_sent",
            event_id=str(event.id),
            count=0,
        )
        return 0

    # Build frontend URL
    frontend_base_url = frontend_base_url_for(event.organization)
    frontend_url = f"{frontend_base_url}/events/{event.id}"

    # Format dates in event's timezone
    event_start_formatted = format_event_datetime(event.start, event)
    event_end_formatted = format_event_end(event)

    # Format registration opens date if available
    registration_opens_at = None
    if hasattr(event, "registration_opens_at") and event.registration_opens_at:
        registration_opens_at = format_event_datetime(event.registration_opens_at, event)

    # Pre-compute event-level data outside the loop to avoid N+1 queries
    questionnaire_required = event.org_questionnaires.exists()

    # Create batch checker for O(1) address visibility lookups
    batch_checker = BatchParticipationChecker(event)

    # Pre-compute full address (only computed if any user can see it)
    full_address = event.full_address()
    maps_url = event.location_maps_url or ""

    # Build list of notifications to create
    notifications_data: list[NotificationData] = []

    for user in eligible_users:
        # Check address visibility per user (O(1) set lookup via batch checker)
        if user.is_superuser or user.is_staff or batch_checker.can_see_address(user.id):
            event_location = full_address
            address_url = maps_url
        else:
            event_location = ""
            address_url = ""

        context: dict[str, t.Any] = {
            "event_id": str(event.id),
            "event_name": event.name,
            "event_description": event.description or "",
            "event_start": event.start.isoformat() if event.start else "",
            "event_start_formatted": event_start_formatted,
            "event_location": event_location,
            "event_url": frontend_url,
            "organization_id": str(event.organization.id),
            "organization_name": event.organization.name,
            "rsvp_required": not event.requires_ticket,
            "tickets_available": event.requires_ticket,
            "questionnaire_required": questionnaire_required,
        }

        if event_end_formatted:
            context["event_end"] = event.end.isoformat()
            context["event_end_formatted"] = event_end_formatted
        if registration_opens_at:
            context["registration_opens_at"] = registration_opens_at
        if address_url:
            context["address_url"] = address_url

        notifications_data.append(
            NotificationData(
                notification_type=NotificationType.EVENT_OPEN,
                user=user,
                context=context,
            )
        )

    # Bulk create all notifications (single INSERT)
    created_notifications = bulk_create_notifications(notifications_data)

    # Dispatch all notifications in a batch task
    notification_ids = [str(n.id) for n in created_notifications]
    dispatch_notifications_batch.delay(notification_ids)

    logger.info(
        "event_open_notifications_sent",
        event_id=str(event.id),
        count=len(created_notifications),
    )

    return len(created_notifications)


def _collect_series_digest_candidates(
    series: EventSeries,
    visibility: str,
) -> dict[UUID, RevelUser]:
    """Build the visibility-aware candidate set for the series digest.

    Returns a mapping of user id to RevelUser. Owner and staff are always
    included; members are added for ``MEMBERS_ONLY``/``PUBLIC``, followers
    only for ``PUBLIC``.
    """
    from events.models import Event as EventModel
    from events.service.follow_service import get_followers_for_new_event_notification

    broadcasts_to_members = visibility in (
        EventModel.Visibility.MEMBERS_ONLY,
        EventModel.Visibility.PUBLIC,
    )
    broadcasts_to_followers = visibility == EventModel.Visibility.PUBLIC

    organization = series.organization
    recipients_by_id: dict[UUID, RevelUser] = {}

    if organization.owner_id:
        recipients_by_id[organization.owner_id] = organization.owner

    for user in organization.staff_members.all():
        recipients_by_id[user.id] = user

    if broadcasts_to_members:
        member_users = RevelUser.objects.filter(id__in=visible_member_user_ids(organization.id))
        for user in member_users:
            recipients_by_id[user.id] = user

    if broadcasts_to_followers:
        for user, _notification_type in get_followers_for_new_event_notification(organization, series):
            recipients_by_id[user.id] = user

    return recipients_by_id


def _filter_by_series_digest_preferences(
    recipients_by_id: dict[UUID, RevelUser],
) -> list[RevelUser]:
    """Filter candidate recipients by their NotificationPreference rows.

    Users who silenced all notifications or disabled ``SERIES_EVENTS_GENERATED``
    specifically are dropped. Preferences are fetched in one query keyed by
    user id to avoid an N+1 explosion when the candidate set is large.
    A missing preference row is created with the canonical defaults (#1270), so a guest keeps the guest defaults.
    """
    from notifications.models import NotificationPreference

    candidate_ids = list(recipients_by_id.keys())
    prefs_by_user_id = {p.user_id: p for p in NotificationPreference.objects.filter(user_id__in=candidate_ids)}

    eligible_recipients: list[RevelUser] = []
    for user_id, user in recipients_by_id.items():
        prefs = prefs_by_user_id.get(user_id) or get_or_create_preferences(user)
        if prefs.silence_all_notifications:
            continue
        if not prefs.is_notification_type_enabled(NotificationType.SERIES_EVENTS_GENERATED):
            continue
        eligible_recipients.append(user)
    return eligible_recipients


def notify_series_events_generated(series: EventSeries, events: list[Event]) -> int:
    """Send a digest notification when recurring events are materialized.

    Mirrors the audience that would normally receive ``EVENT_OPEN`` for each
    occurrence, *gated by the template event's visibility*. Per-event
    ``EVENT_OPEN`` notifications are suppressed during materialization, so
    this digest must reach everyone in that audience instead.

    Visibility rules (match ``get_eligible_users_for_event_notification`` and
    the ``handle_event_opened_notify_followers`` signal):

    - ``STAFF_ONLY``: only organization staff and owners.
    - ``MEMBERS_ONLY``: staff, owners, and active/paused members.
    - ``PRIVATE`` / ``UNLISTED``: only staff and owners. (PRIVATE/UNLISTED
      events are explicitly-shared; we do not broadcast them to members or
      followers.)
    - ``PUBLIC``: staff, owners, active/paused members, plus org/series
      followers who opted in to new-event notifications.

    Note: ``STAFF_ONLY``, ``PRIVATE``, and ``UNLISTED`` all resolve to
    the same audience (staff + owner) for this *digest* notification.
    Per-event ``EVENT_OPEN`` notifications may treat them differently
    (e.g. PRIVATE could notify explicitly-invited users), but the digest
    is a broadcast about upcoming occurrences and deliberately limits the
    audience to avoid leaking non-public events to followers or members.

    Only OPEN occurrences go to that audience. DRAFT occurrences produce a
    separate notice of the same type for staff and owners only, because
    members and followers cannot see drafts. Any status other than OPEN counts
    as unpublished. A mixed batch runs the candidate and preference queries twice.

    Each candidate recipient is then filtered through their
    ``NotificationPreference``: users who silenced all notifications or
    disabled ``SERIES_EVENTS_GENERATED`` are dropped.

    .. note::
        This helper issues a small fixed number of independent DB queries on
        every call. It is safe to invoke once per series, but **not** safe to
        call inside a tight loop without per-call prefetching. Callers
        operating in a loop (e.g. the daily Celery beat) must prefetch
        ``organization__owner``, ``organization__staff_members``, and
        ``template_event`` on the series queryset to avoid N+1 explosion.

    Args:
        series: The EventSeries that generated events.
        events: List of newly created Event instances.

    Returns:
        Number of notifications sent.
    """
    if not events:
        return 0

    template = series.template_event
    if template is None:
        # A series without a template cannot have its visibility determined.
        # This is a broken-state safeguard; generation should never succeed
        # without a template, but we refuse to broadcast blindly if it does.
        logger.warning(
            "series_events_generated_digest_skipped_no_template",
            series_id=str(series.id),
            events_count=len(events),
        )
        return 0

    open_events = [e for e in events if e.status == Event.EventStatus.OPEN]
    unpublished_events = [e for e in events if e.status != Event.EventStatus.OPEN]
    sent = 0
    if open_events:
        sent += _send_series_digest(series, open_events, template.visibility, staff_only=False)
    if unpublished_events:
        # Drafts are invisible to members and followers: only staff and owners hear about them.
        sent += _send_series_digest(series, unpublished_events, template.visibility, staff_only=True)
    return sent


def _send_series_digest(series: EventSeries, events: list[Event], visibility: str, *, staff_only: bool) -> int:
    """Create and dispatch one digest for ``events``; ``staff_only`` limits it to owner and staff."""
    from notifications.tasks import dispatch_notifications_batch

    organization = series.organization
    frontend_base_url = frontend_base_url_for(organization)
    series_url = f"{frontend_base_url}/events/{organization.slug}/series/{series.slug}"

    context: dict[str, t.Any] = {
        "organization_id": str(organization.id),
        "organization_name": organization.name,
        "event_series_id": str(series.id),
        "event_series_name": series.name,
        "events_count": len(events),
        "series_url": series_url,
        "is_draft": staff_only,
    }

    audience_visibility = Event.Visibility.STAFF_ONLY if staff_only else visibility
    recipients_by_id = _collect_series_digest_candidates(series, audience_visibility)
    eligible_recipients = _filter_by_series_digest_preferences(recipients_by_id)

    notifications_data: list[NotificationData] = [
        NotificationData(
            notification_type=NotificationType.SERIES_EVENTS_GENERATED,
            user=user,
            context=context,
        )
        for user in eligible_recipients
    ]

    if not notifications_data:
        return 0

    created_notifications = bulk_create_notifications(notifications_data)
    notification_ids = [str(n.id) for n in created_notifications]
    transaction.on_commit(lambda: dispatch_notifications_batch.delay(notification_ids))

    logger.info(
        "series_events_generated_notifications_sent",
        series_id=str(series.id),
        events_count=len(events),
        visibility=audience_visibility,
        staff_only=staff_only,
        recipient_count=len(created_notifications),
    )

    return len(created_notifications)
