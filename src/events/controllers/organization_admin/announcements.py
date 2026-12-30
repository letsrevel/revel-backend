"""Organization admin announcements controller."""

import typing as t

from django.db.models import QuerySet
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query
from ninja.errors import HttpError
from ninja_extra import route
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate
from ninja_extra.searching import Searching, searching
from pydantic import UUID4

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.throttling import SendAnnouncementThrottle, UserDefaultThrottle, WriteThrottle
from events import filters, models
from events.controllers.permissions import OrganizationPermission, require_permission_on_event
from events.schema.announcement import (
    AnnouncementCreateSchema,
    AnnouncementListSchema,
    AnnouncementScheduleSchema,
    AnnouncementSchema,
    AnnouncementUpdateSchema,
    RecipientCountSchema,
)
from events.service import announcement_service
from oauth.permissions import RequireScope

from .base import OrganizationAdminBaseController


@api_controller(
    "/organization-admin/{slug}",
    auth=ScopedJWTAuth(),
    tags=["Organization Admin - Announcements"],
    throttle=WriteThrottle(),
    permissions=[RequireScope("org:read"), OrganizationPermission("send_announcements")],
)
class OrganizationAdminAnnouncementsController(OrganizationAdminBaseController):
    """Organization announcement management endpoints."""

    def _require_on_event(self, organization: models.Organization, event_id: t.Any) -> None:
        """An announcement to one event's attendees also needs ``send_announcements`` on that event."""
        request = t.cast(HttpRequest, self.context.request)  # type: ignore[union-attr]
        require_permission_on_event(request, organization, "send_announcements", event_id)

    @route.get(
        "/announcements",
        url_name="list_announcements",
        response=PaginatedResponseSchema[AnnouncementListSchema],
        throttle=UserDefaultThrottle(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    @searching(Searching, search_fields=["title"])
    def list_announcements(
        self,
        slug: str,
        params: t.Annotated[filters.AnnouncementFilterSchema, Query(...)],
    ) -> QuerySet[models.Announcement]:
        """List all announcements for this organization.

        Returns paginated list of announcements with filtering and search support.
        Includes both draft and sent announcements.

        **Filtering:**
        - `status`: Filter by draft or sent status
        - `event_id`: Filter by target event
        - `has_event`: Filter by whether announcement targets an event

        **Search:**
        - Search by announcement title
        """
        organization = self.get_one(slug)
        return params.filter(
            models.Announcement.objects.filter(organization=organization)
            .select_related("event")
            .defer("event__checkboxes")
            .order_by("-created_at")
        ).distinct()

    @route.post(
        "/announcements",
        url_name="create_announcement",
        response={201: AnnouncementSchema},
    )
    def create_announcement(
        self,
        slug: str,
        payload: AnnouncementCreateSchema,
    ) -> models.Announcement:
        """Create a new draft announcement.

        Creates an announcement in draft status. Use the send endpoint to dispatch
        notifications to recipients.

        **Targeting Options** (exactly one must be selected):
        - `event_id`: Target event attendees (ticket holders and RSVPs)
        - `target_all_members`: Target all active organization members
        - `target_tier_ids`: Target members of specific membership tiers
        - `target_staff_only`: Target only organization staff

        **Fields:**
        - `title`: Announcement title (max 150 chars)
        - `body`: Announcement body (markdown supported)
        - `past_visibility`: If true, new attendees/members can see the announcement
          after it was sent (default: true)
        """
        organization = self.get_one(slug)
        self._require_on_event(organization, payload.event_id)
        try:
            announcement = announcement_service.create_announcement(
                organization=organization,
                user=self.user(),
                payload=payload,
            )
        except ValueError as e:
            raise HttpError(422, str(e))
        # Reload with prefetched data for schema
        return models.Announcement.objects.full().get(id=announcement.id)

    @route.get(
        "/announcements/{announcement_id}",
        url_name="get_announcement",
        response=AnnouncementSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
    ) -> models.Announcement:
        """Get details of a specific announcement.

        Returns full announcement details including targeting configuration,
        status, and recipient count (if sent).
        """
        organization = self.get_one(slug)
        return get_object_or_404(
            models.Announcement.objects.full(),
            id=announcement_id,
            organization=organization,
        )

    @route.put(
        "/announcements/{announcement_id}",
        url_name="update_announcement",
        response=AnnouncementSchema,
    )
    def update_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
        payload: AnnouncementUpdateSchema,
    ) -> models.Announcement:
        """Update a draft or scheduled announcement.

        Only DRAFT or SCHEDULED announcements can be updated. Sent announcements
        remain immutable.

        All fields are optional - only provided fields will be updated.
        """
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects,
            id=announcement_id,
            organization=organization,
            status__in=[
                models.Announcement.AnnouncementStatus.DRAFT,
                models.Announcement.AnnouncementStatus.SCHEDULED,
            ],
        )
        self._require_on_event(organization, announcement.event_id)
        if "event_id" in payload.model_fields_set:
            self._require_on_event(organization, payload.event_id)
        try:
            updated = announcement_service.update_announcement(announcement, payload)
        except ValueError as e:
            raise HttpError(422, str(e))
        # Reload with prefetched data for schema
        return models.Announcement.objects.full().get(id=updated.id)

    @route.delete(
        "/announcements/{announcement_id}",
        url_name="delete_announcement",
        response={204: None},
    )
    def delete_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
    ) -> tuple[int, None]:
        """Delete a draft or scheduled announcement.

        Only DRAFT or SCHEDULED announcements can be deleted. Sent announcements
        are preserved for audit purposes.
        """
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects,
            id=announcement_id,
            organization=organization,
            status__in=[
                models.Announcement.AnnouncementStatus.DRAFT,
                models.Announcement.AnnouncementStatus.SCHEDULED,
            ],
        )
        self._require_on_event(organization, announcement.event_id)
        announcement_service.delete_announcement(announcement)
        return 204, None

    @route.post(
        "/announcements/{announcement_id}/send",
        url_name="send_announcement",
        response=AnnouncementSchema,
        throttle=SendAnnouncementThrottle(),
    )
    def send_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
    ) -> models.Announcement:
        """Send a draft announcement to all recipients.

        Creates notifications for all targeted recipients and updates the
        announcement status to sent. The announcement becomes immutable after
        sending.

        Notifications are dispatched asynchronously and respect user notification
        preferences.

        **Returns:**
        Updated announcement with:
        - `status`: "sent"
        - `sent_at`: Timestamp when sent
        - `recipient_count`: Number of notifications created
        """
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects.select_related("organization", "event", "created_by"),
            id=announcement_id,
            organization=organization,
            status=models.Announcement.AnnouncementStatus.DRAFT,
        )
        self._require_on_event(organization, announcement.event_id)
        announcement_service.send_announcement(announcement)
        # Reload with prefetched data for schema
        return models.Announcement.objects.full().get(id=announcement.id)

    @route.post(
        "/announcements/{announcement_id}/schedule",
        url_name="schedule_announcement",
        response=AnnouncementSchema,
    )
    def schedule_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
        payload: AnnouncementScheduleSchema,
    ) -> models.Announcement:
        """Schedule a draft announcement for a future absolute or relative time.

        Body is either ``scheduled_at`` (absolute) or
        ``schedule_anchor`` + ``schedule_offset_minutes`` (relative to event start/end).
        Relative scheduling requires an event-targeted announcement.
        """
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects.select_related("event"),
            id=announcement_id,
            organization=organization,
            status=models.Announcement.AnnouncementStatus.DRAFT,
        )
        self._require_on_event(organization, announcement.event_id)
        try:
            announcement_service.schedule_announcement(
                announcement,
                scheduled_at=payload.scheduled_at,
                schedule_anchor=payload.schedule_anchor,
                schedule_offset_minutes=payload.schedule_offset_minutes,
            )
        except ValueError as e:
            raise HttpError(422, str(e))
        return models.Announcement.objects.full().get(id=announcement.id)

    @route.post(
        "/announcements/{announcement_id}/unschedule",
        url_name="unschedule_announcement",
        response=AnnouncementSchema,
    )
    def unschedule_announcement(
        self,
        slug: str,
        announcement_id: UUID4,
    ) -> models.Announcement:
        """Revert a scheduled announcement to draft and clear its schedule."""
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects,
            id=announcement_id,
            organization=organization,
            status=models.Announcement.AnnouncementStatus.SCHEDULED,
        )
        self._require_on_event(organization, announcement.event_id)
        try:
            announcement_service.unschedule_announcement(announcement)
        except ValueError as e:
            raise HttpError(422, str(e))
        return models.Announcement.objects.full().get(id=announcement.id)

    @route.get(
        "/announcements/{announcement_id}/recipient-count",
        url_name="get_announcement_recipient_count",
        response=RecipientCountSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_recipient_count(
        self,
        slug: str,
        announcement_id: UUID4,
    ) -> dict[str, int]:
        """Get the recipient count for an announcement.

        Useful for previewing how many users will receive the announcement
        before sending. Works for both draft and sent announcements.

        For sent announcements, returns the stored recipient_count.
        For drafts, calculates the current recipient count based on targeting.
        """
        organization = self.get_one(slug)
        announcement = get_object_or_404(
            models.Announcement.objects.select_related("event").prefetch_related("target_tiers"),
            id=announcement_id,
            organization=organization,
        )

        if announcement.status == models.Announcement.AnnouncementStatus.SENT:
            count = announcement.recipient_count
        else:
            count = announcement_service.get_recipient_count(announcement)

        return {"count": count}
