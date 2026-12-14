"""Service layer for organization announcements.

This module handles announcement CRUD operations and notification delivery.
"""

import datetime as dt
import typing as t
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from events.models import (
    Announcement,
    Event,
    EventRSVP,
    MembershipTier,
    Organization,
    Ticket,
)
from events.schema.announcement import AnnouncementCreateSchema, AnnouncementUpdateSchema
from events.utils.frontend_urls import frontend_base_url_for
from events.utils.membership_access import eligible_member_user_ids
from notifications.enums import NotificationType
from notifications.service.dispatcher import NotificationData, bulk_create_notifications

logger = structlog.get_logger(__name__)

# Error messages
_ERR_EVENT_NOT_FOUND: str = _("Event not found or does not belong to this organization")  # type: ignore[assignment]


def _validate_announcement_has_targeting(announcement: Announcement) -> None:
    """Ensure announcement has at least one targeting option.

    Args:
        announcement: Announcement to validate.

    Raises:
        ValueError: If no targeting option is active.
    """
    has_targeting = any(
        [
            announcement.event_id is not None,
            announcement.target_all_members,
            announcement.target_tiers.exists(),
            announcement.target_staff_only,
        ]
    )
    if not has_targeting:
        raise ValueError(
            str(
                _(
                    "Announcement must have at least one targeting option: "
                    "event, target_all_members, target_tiers, or target_staff_only"
                )
            )
        )


def _resolve_target_tiers(organization: Organization, tier_ids: list[UUID]) -> list[MembershipTier]:
    """Resolve announcement target tiers of the organization (unknown or foreign ids are dropped, as before).

    Raises:
        ValueError: If an id is a TEMPORARY (day-membership) tier, which has no members to target.
    """
    tiers = list(MembershipTier.objects.filter(id__in=tier_ids, organization=organization))
    if any(tier.kind == MembershipTier.Kind.TEMPORARY for tier in tiers):
        raise ValueError(str(_("Temporary membership tiers cannot be targeted by announcements.")))
    return tiers


@transaction.atomic
def create_announcement(
    organization: Organization,
    user: RevelUser,
    payload: AnnouncementCreateSchema,
) -> Announcement:
    """Create a draft announcement.

    Args:
        organization: Organization creating the announcement.
        user: User creating the announcement.
        payload: Validated announcement data.

    Returns:
        Created announcement instance.
    """
    # Validate event belongs to organization if specified. Recurring-series
    # template events are excluded: they are internal blueprints and must not
    # be targetable by user-facing announcements.
    event: Event | None = None
    if payload.event_id:
        event = (
            Event.objects.exclude_templates()
            .filter(
                id=payload.event_id,
                organization=organization,
            )
            .first()
        )
        if not event:
            raise ValueError(_ERR_EVENT_NOT_FOUND)

    # Resolved before any write: a handled error does not roll back under ATOMIC_REQUESTS.
    target_tiers = _resolve_target_tiers(organization, payload.target_tier_ids) if payload.target_tier_ids else []

    # Create announcement
    announcement = Announcement.objects.create(
        organization=organization,
        event=event,
        title=payload.title,
        body=payload.body,
        target_all_members=payload.target_all_members,
        target_staff_only=payload.target_staff_only,
        past_visibility=payload.past_visibility,
        resend_to_new_signups=payload.resend_to_new_signups,
        created_by=user,
        status=Announcement.AnnouncementStatus.DRAFT,
    )

    if target_tiers:
        announcement.target_tiers.set(target_tiers)

    logger.info(
        "announcement_created",
        announcement_id=str(announcement.id),
        organization_id=str(organization.id),
        created_by=str(user.id),
    )

    return announcement


def _apply_event_id_update(announcement: Announcement, event_id: UUID | None) -> None:
    """Resolve and apply an ``event_id`` update on an announcement.

    Recurring-series template events are excluded: they are internal blueprints
    and must not be targetable.

    Args:
        announcement: Announcement being updated.
        event_id: New event id, or ``None`` to clear the event target.

    Raises:
        ValueError: If the event does not exist or belongs to another organization.
    """
    if event_id is None:
        announcement.event = None
        return
    event = (
        Event.objects.exclude_templates()
        .filter(
            id=event_id,
            organization=announcement.organization,
        )
        .first()
    )
    if not event:
        raise ValueError(_ERR_EVENT_NOT_FOUND)
    announcement.event = event


_TARGETING_FIELDS = ("event_id", "target_all_members", "target_staff_only")


def _reset_targeting_if_sent(
    announcement: Announcement, update_data: dict[str, t.Any], tier_ids: list[UUID] | None
) -> bool:
    """Reset the event and flag targets when the payload sets a targeting option.

    Targeting options are mutually exclusive and the schema guarantees exactly one is enabled in such a payload,
    so it replaces the whole audience. The tiers are cleared by the caller.

    Returns:
        Whether the payload sets a targeting option.
    """
    sent = any(update_data.get(key) is not None for key in _TARGETING_FIELDS) or bool(tier_ids)
    if sent:
        announcement.event = None
        announcement.target_all_members = False
        announcement.target_staff_only = False
    return sent


def _lock_announcement(
    announcement: Announcement, allowed: tuple[Announcement.AnnouncementStatus, ...], error: str
) -> Announcement:
    """Lock the announcement row, re-read it and check its status on the locked row (#1809).

    A send that committed after the caller loaded the instance must not be overwritten by a stale save.
    Only the announcement row is locked (``of=("self",)``), never the joined organization or event.
    Call inside ``transaction.atomic``.

    Args:
        announcement: The caller's (possibly stale) instance. Only its pk is used.
        allowed: Statuses the locked row may have.
        error: Message of the ``ValueError`` raised when the locked row has another status.

    Returns:
        The locked row, freshly loaded. The argument is not mutated.

    Raises:
        Http404: If the announcement was deleted after the caller loaded it.
        ValueError: With ``error`` if the locked row is not in an allowed status.
    """
    locked = get_object_or_404(
        Announcement.objects.select_related("organization", "event").select_for_update(of=("self",)),
        pk=announcement.pk,
    )
    if locked.status not in allowed:
        raise ValueError(error)
    return locked


@transaction.atomic
def update_announcement(
    announcement: Announcement,
    payload: AnnouncementUpdateSchema,
) -> Announcement:
    """Update a draft or scheduled announcement.

    Args:
        announcement: Announcement to update. Its status is re-checked on the locked row.
        payload: Validated update data.

    Returns:
        The updated announcement, freshly loaded from the locked row.

    Raises:
        Http404: If the announcement was deleted after the caller loaded it.
        ValueError: If announcement is neither a draft nor scheduled.
    """
    announcement = _lock_announcement(
        announcement,
        (Announcement.AnnouncementStatus.DRAFT, Announcement.AnnouncementStatus.SCHEDULED),
        str(_("Only draft or scheduled announcements can be updated")),
    )

    update_data = payload.model_dump(exclude_unset=True)
    tiers_sent = "target_tier_ids" in update_data
    tier_ids = update_data.pop("target_tier_ids", None)
    # Resolved before any write: a handled error does not roll back under ATOMIC_REQUESTS.
    new_tiers = _resolve_target_tiers(announcement.organization, tier_ids) if tier_ids else []

    targeting_sent = _reset_targeting_if_sent(announcement, update_data, tier_ids)
    fields = {key for key, value in update_data.items() if value is not None and key != "event_id"}
    if targeting_sent:
        fields.update({"event", "target_all_members", "target_staff_only"})

    if "event_id" in update_data:
        _apply_event_id_update(announcement, update_data.pop("event_id"))
        fields.add("event")

    # Handle target_tier_ids specially: null or [] clears
    if tiers_sent:
        if new_tiers:
            announcement.target_tiers.set(new_tiers)
        else:
            announcement.target_tiers.clear()
    elif targeting_sent:
        announcement.target_tiers.clear()

    # Update remaining fields
    for field, value in update_data.items():
        if value is not None:
            setattr(announcement, field, value)

    if announcement.resend_to_new_signups and announcement.event_id is None:
        raise ValueError(str(_("Re-sending to new sign-ups requires an event-targeted announcement")))

    if announcement.schedule_anchor is not None and announcement.event_id is None:
        raise ValueError(str(_("Relative scheduling requires an event-targeted announcement")))

    # Validate that at least one targeting option remains
    _validate_announcement_has_targeting(announcement)

    announcement.save(update_fields=[*fields, "updated_at"])

    logger.info(
        "announcement_updated",
        announcement_id=str(announcement.id),
    )

    return announcement


def schedule_announcement(
    announcement: Announcement,
    *,
    scheduled_at: dt.datetime | None = None,
    schedule_anchor: Announcement.ScheduleAnchor | None = None,
    schedule_offset_minutes: int | None = None,
) -> Announcement:
    """Move a DRAFT announcement to SCHEDULED.

    Provide either an absolute ``scheduled_at`` or a relative
    (``schedule_anchor`` + ``schedule_offset_minutes``) schedule. The resolved
    send time must be in the future.

    Args:
        announcement: Draft announcement to schedule. Its status is re-checked on the locked row.
        scheduled_at: Absolute send time (mutually exclusive with relative scheduling).
        schedule_anchor: Anchor for a relative schedule (event start or end).
        schedule_offset_minutes: Signed minutes from the anchor.

    Returns:
        The scheduled announcement, freshly loaded from the locked row.

    Raises:
        Http404: If the announcement was deleted after the caller loaded it.
        ValueError: If not a draft, the schedule is unresolvable, or it is in the past.
    """
    with transaction.atomic():
        locked = _lock_announcement(
            announcement,
            (Announcement.AnnouncementStatus.DRAFT,),
            str(_("Only draft announcements can be scheduled")),
        )
        _schedule_locked(locked, scheduled_at, schedule_anchor, schedule_offset_minutes)
    return locked


def _schedule_locked(
    announcement: Announcement,
    scheduled_at: dt.datetime | None,
    schedule_anchor: Announcement.ScheduleAnchor | None,
    schedule_offset_minutes: int | None,
) -> None:
    """Validate the schedule and save it on a locked DRAFT announcement."""
    announcement.scheduled_at = scheduled_at
    announcement.schedule_anchor = schedule_anchor
    announcement.schedule_offset_minutes = schedule_offset_minutes

    is_relative = announcement.schedule_anchor is not None or announcement.schedule_offset_minutes is not None
    if is_relative and (announcement.schedule_anchor is None or announcement.schedule_offset_minutes is None):
        raise ValueError(str(_("Relative scheduling requires both an anchor and an offset")))

    resolved = announcement.effective_send_at
    if resolved is None:
        raise ValueError(str(_("Could not resolve a scheduled time (relative scheduling requires an event)")))
    if resolved <= timezone.now():
        raise ValueError(str(_("Scheduled time must be in the future")))

    announcement.status = Announcement.AnnouncementStatus.SCHEDULED
    announcement.save(
        update_fields=["status", "scheduled_at", "schedule_anchor", "schedule_offset_minutes", "updated_at"]
    )
    logger.info("announcement_scheduled", announcement_id=str(announcement.id), send_at=resolved.isoformat())


def delete_announcement(announcement: Announcement) -> None:
    """Delete a DRAFT or SCHEDULED announcement. Sent announcements are kept for audit.

    Args:
        announcement: Announcement to delete. Its status is re-checked on the locked row.

    Raises:
        Http404: If the announcement was deleted, or sent, after the caller loaded it.
            This matches the controller lookup, which also answers 404 for a sent announcement.
    """
    with transaction.atomic():
        # Lock first: a send that committed after the caller's load must not lose its audit row.
        locked = get_object_or_404(
            Announcement.objects.select_for_update().filter(
                status__in=(Announcement.AnnouncementStatus.DRAFT, Announcement.AnnouncementStatus.SCHEDULED)
            ),
            pk=announcement.pk,
        )
        locked.delete()


def unschedule_announcement(announcement: Announcement) -> Announcement:
    """Revert a SCHEDULED announcement to DRAFT and clear its schedule.

    Args:
        announcement: Scheduled announcement to revert. Its status is re-checked on the locked row.

    Returns:
        The reverted draft announcement, freshly loaded from the locked row.

    Raises:
        Http404: If the announcement was deleted after the caller loaded it.
        ValueError: If the announcement is not scheduled.
    """
    with transaction.atomic():
        locked = _lock_announcement(
            announcement,
            (Announcement.AnnouncementStatus.SCHEDULED,),
            str(_("Only scheduled announcements can be unscheduled")),
        )

        locked.status = Announcement.AnnouncementStatus.DRAFT
        locked.scheduled_at = None
        locked.schedule_anchor = None
        locked.schedule_offset_minutes = None
        locked.save(
            update_fields=["status", "scheduled_at", "schedule_anchor", "schedule_offset_minutes", "updated_at"]
        )
    logger.info("announcement_unscheduled", announcement_id=str(locked.id))
    return locked


def get_recipients(announcement: Announcement) -> QuerySet[RevelUser]:
    """Get the recipients for an announcement.

    Determines recipients based on targeting options:
    - event: Event attendees (active/checked-in tickets, YES RSVPs)
    - target_all_members: All active organization members
    - target_tiers: Members of specified membership tiers
    - target_staff_only: Organization staff members

    Args:
        announcement: Announcement to get recipients for.

    Returns:
        QuerySet of RevelUser instances who should receive the announcement.
    """
    if announcement.event:
        return _get_event_recipients(announcement.event)

    if announcement.target_all_members:
        return _get_all_members_recipients(announcement.organization)

    # Check target_tiers - need to evaluate if any exist
    target_tier_ids = list(announcement.target_tiers.values_list("id", flat=True))
    if target_tier_ids:
        return _get_tier_recipients(announcement.organization, target_tier_ids)

    if announcement.target_staff_only:
        return _get_staff_recipients(announcement.organization)

    return RevelUser.objects.none()


def _get_event_recipients(event: Event) -> QuerySet[RevelUser]:
    """Get recipients for an event-targeted announcement.

    Includes:
    - Users with active or checked-in tickets
    - Users with YES RSVPs

    Args:
        event: Event to get attendees for.

    Returns:
        QuerySet of users who are event attendees.
    """
    # Get ticket holder user IDs (ACTIVE and CHECKED_IN tickets)
    # Note: AT_THE_DOOR tickets are now created as ACTIVE, so no special handling needed
    ticket_user_ids = set(Ticket.objects.attending().filter(event=event).values_list("user_id", flat=True))

    # Get RSVP user IDs
    rsvp_user_ids = set(
        EventRSVP.objects.filter(
            event=event,
            status=EventRSVP.RsvpStatus.YES,
        ).values_list("user_id", flat=True)
    )

    # Combine all user IDs
    all_user_ids = ticket_user_ids | rsvp_user_ids

    if not all_user_ids:
        return RevelUser.objects.none()

    return RevelUser.objects.filter(id__in=all_user_ids)


def _get_all_members_recipients(organization: Organization) -> QuerySet[RevelUser]:
    """Get all active members of an organization.

    Args:
        organization: Organization to get members for.

    Returns:
        QuerySet of active member users.
    """
    return RevelUser.objects.filter(id__in=eligible_member_user_ids(organization.id))


def _get_tier_recipients(
    organization: Organization,
    tier_ids: list[UUID],
) -> QuerySet[RevelUser]:
    """Get members of specific membership tiers.

    Args:
        organization: Organization to get members for.
        tier_ids: List of tier IDs to include.

    Returns:
        QuerySet of members in the specified tiers.
    """
    return RevelUser.objects.filter(id__in=eligible_member_user_ids(organization.id, tier_ids))


def _get_staff_recipients(organization: Organization) -> QuerySet[RevelUser]:
    """Get staff members of an organization.

    Args:
        organization: Organization to get staff for.

    Returns:
        QuerySet of staff member users.
    """
    return RevelUser.objects.filter(
        organization_staff_memberships__organization=organization,
    ).distinct()


def get_recipient_count(announcement: Announcement) -> int:
    """Get the count of recipients for an announcement.

    This is useful for previewing before sending.

    Args:
        announcement: Announcement to count recipients for.

    Returns:
        Number of users who would receive the announcement.
    """
    return get_recipients(announcement).exclude(_muted_by_q(announcement)).count()


def _muted_by_q(announcement: Announcement) -> Q:
    """Users who muted the announcement's organization (per-org opt-out, #1031)."""
    return Q(notification_preferences__muted_organizations=announcement.organization_id)


@transaction.atomic
def send_announcement(announcement: Announcement) -> int:
    """Send a draft or scheduled announcement to all recipients.

    Locks the row, snapshots recipients, marks the announcement SENT, and
    dispatches notifications. Accepts DRAFT (manual send) or SCHEDULED (beat sweep).

    Args:
        announcement: Announcement to send (must be DRAFT or SCHEDULED).

    Returns:
        Number of notifications created.

    Raises:
        ValueError: If the announcement is not DRAFT or SCHEDULED.
    """
    # A 404, not a 500, when a concurrent delete removed the row (#1644). The sweep task holds this lock already.
    announcement = get_object_or_404(
        Announcement.objects.select_related("organization").select_for_update(of=("self",)), pk=announcement.pk
    )

    sendable = (Announcement.AnnouncementStatus.DRAFT, Announcement.AnnouncementStatus.SCHEDULED)
    if announcement.status not in sendable:
        raise ValueError(str(_("Only draft or scheduled announcements can be sent")))

    recipients = list(get_recipients(announcement).select_related("notification_preferences"))
    # Muted users are dropped inside _deliver_to_recipients, so the count reflects actual sends.
    recipient_count = _deliver_to_recipients(announcement, recipients)

    announcement.status = Announcement.AnnouncementStatus.SENT
    announcement.sent_at = timezone.now()
    announcement.recipient_count = recipient_count
    announcement.save(update_fields=["status", "sent_at", "recipient_count"])

    if recipient_count == 0:
        logger.info("announcement_sent_no_recipients", announcement_id=str(announcement.id))
        return 0

    logger.info("announcement_sent", announcement_id=str(announcement.id), recipient_count=recipient_count)
    return recipient_count


@transaction.atomic
def resend_to_new_recipients(announcement: Announcement) -> int:
    """Re-deliver a sent announcement to attendees who joined after it was sent.

    Computes the delta = current recipients MINUS users who already hold an
    ``ORG_ANNOUNCEMENT`` notification for this announcement (the dedup ledger),
    then delivers to and counts only the new users. The caller (beat sweep) is
    responsible for excluding announcements whose event has ended.

    Args:
        announcement: A SENT announcement configured for resending.

    Returns:
        Number of new recipients notified.

    Raises:
        ValueError: If the announcement is not SENT or not configured for resending.
    """
    from notifications.models import Notification

    announcement = (
        Announcement.objects.select_related("organization").select_for_update(of=("self",)).get(pk=announcement.pk)
    )
    if announcement.status != Announcement.AnnouncementStatus.SENT:
        raise ValueError(str(_("Only sent announcements can be resent")))
    if not announcement.resend_to_new_signups:
        raise ValueError(str(_("Announcement is not configured for resending")))

    now = timezone.now()
    if announcement.event is not None and announcement.event.end <= now:
        return 0

    current_ids = set(get_recipients(announcement).values_list("id", flat=True))
    notified_ids = set(
        Notification.objects.filter(
            notification_type=NotificationType.ORG_ANNOUNCEMENT,
            context__announcement_id=str(announcement.id),
        ).values_list("user_id", flat=True)
    )
    new_ids = current_ids - notified_ids
    if not new_ids:
        return 0

    recipients = list(RevelUser.objects.filter(id__in=new_ids).select_related("notification_preferences"))
    sent = _deliver_to_recipients(announcement, recipients)
    if sent:
        Announcement.objects.filter(pk=announcement.pk).update(recipient_count=F("recipient_count") + sent)
        announcement.refresh_from_db(fields=["recipient_count"])
    logger.info("announcement_resent_to_new_signups", announcement_id=str(announcement.id), new_recipients=sent)
    return sent


def _deliver_to_recipients(announcement: Announcement, recipients: list[RevelUser]) -> int:
    """Create notifications for the given recipients and dispatch them.

    Shared by the initial send, the scheduled send, and the resend-to-new-signups flow, so
    this is the single choke point for the per-organization announcement mute (#1031).
    Users who muted the organization still get the ORG_ANNOUNCEMENT notification row,
    created already read and never dispatched: that row is the read-access ledger
    (``is_user_eligible_for_announcement``) and the resend de-dup key, so a mute stops
    delivery without hiding the announcement or looping the resend sweep.

    Args:
        announcement: Announcement providing the notification context.
        recipients: Users to notify (already de-duplicated).

    Returns:
        Number of notifications dispatched (muted recipients are not counted).
    """
    from notifications.models import Notification
    from notifications.tasks import dispatch_notifications_batch

    if not recipients:
        return 0
    # One query over the org's muters (small set) instead of one per recipient.
    muted_ids = set(RevelUser.objects.filter(_muted_by_q(announcement)).values_list("id", flat=True))

    context = _build_notification_context(announcement)
    notifications_data: list[NotificationData] = [
        NotificationData(
            notification_type=NotificationType.ORG_ANNOUNCEMENT,
            user=user,
            context=context,
        )
        for user in recipients
    ]
    created_notifications = bulk_create_notifications(notifications_data)
    muted_notification_ids = [n.id for n in created_notifications if n.user_id in muted_ids]
    if muted_notification_ids:
        Notification.objects.filter(id__in=muted_notification_ids).update(read_at=timezone.now())
    notification_ids = [str(n.id) for n in created_notifications if n.user_id not in muted_ids]
    if notification_ids:
        transaction.on_commit(lambda: dispatch_notifications_batch.delay(notification_ids))
    return len(notification_ids)


def _build_notification_context(announcement: Announcement) -> dict[str, t.Any]:
    """Build the notification context for an announcement.

    Args:
        announcement: Announcement to build context for.

    Returns:
        Context dictionary for the notification.
    """
    frontend_base_url = frontend_base_url_for(announcement.organization)

    context: dict[str, t.Any] = {
        "organization_id": str(announcement.organization.id),
        "organization_name": announcement.organization.name,
        "organization_url": f"{frontend_base_url}/org/{announcement.organization.slug}",
        "announcement_id": str(announcement.id),
        "announcement_title": announcement.title,
        "announcement_body": announcement.body,
        "posted_by_name": (announcement.created_by.display_name if announcement.created_by else ""),
    }

    if announcement.event:
        context["event_id"] = str(announcement.event.id)
        context["event_name"] = announcement.event.name
        context["event_url"] = f"{frontend_base_url}/events/{announcement.event.id}"

    return context


def is_user_eligible_for_announcement(
    announcement: Announcement,
    user: RevelUser,
) -> bool:
    """Check if a user is eligible to see an announcement.

    This is used for visibility checks on public endpoints.

    Note:
        This function performs 1-2 database queries per call (notification check,
        and optionally recipient eligibility check if past_visibility is enabled).
        When used in a loop over multiple announcements, this results in N+1 queries.
        For the current use case (small announcement lists per org/event), this is
        acceptable. If performance becomes an issue with large announcement volumes,
        consider batch-prefetching notification existence.

    Args:
        announcement: Announcement to check.
        user: User to check eligibility for.

    Returns:
        True if user can see the announcement.
    """
    if announcement.status != Announcement.AnnouncementStatus.SENT:
        return False

    # Check if user was a recipient (received notification)
    from notifications.models import Notification

    received_notification = Notification.objects.filter(
        user=user,
        notification_type=NotificationType.ORG_ANNOUNCEMENT,
        context__announcement_id=str(announcement.id),
    ).exists()

    if received_notification:
        return True

    # If past_visibility is enabled, check current eligibility
    if announcement.past_visibility:
        return get_recipients(announcement).filter(id=user.id).exists()

    return False
