import typing as t
from uuid import UUID

from django.db.models import QuerySet
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from ninja import Query
from ninja_extra import route
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate
from ninja_extra.searching import Searching, searching

from accounts.models import RevelUser
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth, OptionalAuth
from common.utils import serve_image_or_placeholder
from events import filters, models, schema
from events.service import announcement_service, attendee_list, event_service

from .base import EventPublicBaseController


@api_controller("/events", auth=OptionalAuth(), tags=["Events"])
class EventPublicDetailsController(EventPublicBaseController):
    """Handles event detail retrieval, resources, and attendee information."""

    @route.get("/{org_slug}/event/{event_slug}", url_name="get_event_by_slug", response=schema.EventDetailSchema)
    def get_event_by_slugs(self, org_slug: str, event_slug: str) -> models.Event:
        """Retrieve event details using human-readable organization and event slugs.

        Use this for clean URLs like /events/tech-meetup/event/monthly-session. Returns 404 if
        the event doesn't exist, or you don't have permission to view it.
        """
        return self.get_one_by_slugs(org_slug, event_slug)

    @route.get("/{uuid:event_id}", url_name="get_event", response=schema.EventDetailSchema)
    def get_event(self, event_id: UUID) -> models.Event:
        """Retrieve full event details by ID.

        Returns comprehensive event information including description, location, times, organization,
        ticket tiers, and visibility settings. Use this to display the event detail page.
        """
        return self.get_one(event_id)

    @route.get("/{uuid:event_id}/cover-art", url_name="event_cover_art", response={200: None, 404: None})
    def get_event_cover_art(self, event_id: UUID) -> HttpResponse:
        """Serve the event's current cover art, or a placeholder.

        Stable URL embedded in Google Wallet save links: it must resolve to an
        image for as long as the event exists, even after the cover art file is
        replaced or removed (old links live in ticket emails forever).
        Bypasses visibility filtering — Google's image fetcher is anonymous,
        and cover art files are already served unauthenticated from /media.
        """
        event = get_object_or_404(models.Event, id=event_id)
        return serve_image_or_placeholder(event.cover_art)

    @route.get(
        "/{uuid:event_id}/attendee-list",
        url_name="event_attendee_list",
        response=PaginatedResponseSchema[schema.AttendeeSchema],
        auth=I18nJWTAuth(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    def get_event_attendees(self, event_id: UUID) -> QuerySet[RevelUser]:
        """Get the list of confirmed attendees for this event.

        Returns users who have RSVPed 'yes' or have active tickets. Visibility is controlled by
        event settings - attendee lists may be hidden from regular attendees. Organization staff
        and event creators always have access.
        """
        event = self.get_one(event_id)
        return attendee_list.get_event_attendee_list(event, self.user())

    @route.get(
        "/{uuid:event_id}/resources",
        url_name="list_event_resources",
        response=PaginatedResponseSchema[schema.AdditionalResourceSchema],
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    @searching(Searching, search_fields=["name", "description"])
    def list_resources(
        self,
        event_id: UUID,
        params: t.Annotated[filters.ResourceFilterSchema, Query(...)],
    ) -> QuerySet[models.AdditionalResource]:
        """Get supplementary resources attached to this event.

        Returns resources like documents, links, or media files provided by event organizers.
        Resources may be public or restricted to attendees only. Supports filtering by type
        (file, link, etc.) and text search.
        """
        event = self.get_one(event_id)
        qs = models.AdditionalResource.objects.for_user(self.maybe_user()).filter(events=event).with_related()
        return params.filter(qs).distinct()

    @route.get(
        "/{uuid:event_id}/dietary-summary",
        url_name="event_dietary_summary",
        response=schema.EventDietarySummarySchema,
        auth=I18nJWTAuth(),
    )
    def get_dietary_summary(self, event_id: UUID) -> schema.EventDietarySummarySchema:
        """Get aggregated dietary restrictions and preferences for event attendees.

        Returns de-identified, aggregated dietary information to help with meal planning for events
        and potlucks. Event organizers/staff see all dietary data (public + private). People who attend
        (an active or checked-in ticket, or a YES RSVP) see the data marked as public by attendees.
        Other callers get empty lists. Data includes counts of restrictions/preferences
        and non-empty notes/comments, but no user associations for privacy.
        """
        event = self.get_one(event_id)
        return event_service.get_event_dietary_summary(event, self.user())

    @route.get(
        "/{uuid:event_id}/pronoun-distribution",
        url_name="event_pronoun_distribution",
        response=schema.EventPronounDistributionSchema,
        auth=I18nJWTAuth(),
    )
    def get_pronoun_distribution(self, event_id: UUID) -> schema.EventPronounDistributionSchema:
        """Get aggregated pronoun distribution for event attendees.

        Returns the distribution of pronouns among confirmed attendees (users with YES RSVPs or
        valid tickets). Helps organizers understand the pronoun breakdown for their event.
        Includes totals for attendees with and without pronouns specified.

        Non-privileged callers get an empty distribution with null totals when the event has
        not opted into publishing it, or when the event hides attendee counts.
        """
        event = self.get_one(event_id)
        return event_service.get_event_pronoun_distribution(event, self.user())

    @route.get(
        "/{uuid:event_id}/announcements",
        url_name="event_announcements",
        response=list[schema.AnnouncementPublicSchema],
        auth=I18nJWTAuth(),
    )
    def list_event_announcements(self, event_id: UUID) -> list[models.Announcement]:
        """List announcements for an event.

        Returns sent announcements that the current user can see. Visibility is based on:
        - User is organization owner or staff (sees all announcements)
        - User received the notification when it was sent, OR
        - User is currently an attendee and announcement has past_visibility enabled

        Announcements are ordered by sent date (newest first).
        """
        event = self.get_one(event_id)
        user = self.user()

        # Get all sent announcements for this event with prefetched data
        announcements = list(
            models.Announcement.objects.filter(
                event=event,
                status=models.Announcement.AnnouncementStatus.SENT,
            )
            .select_related("organization", "event")
            .defer("event__checkboxes")
            .order_by("-sent_at")
        )

        # Owner and staff see all announcements
        if event.organization.is_owner_or_staff(user):
            return announcements

        # Filter to only those the user can see
        visible_announcements = [
            a for a in announcements if announcement_service.is_user_eligible_for_announcement(a, user)
        ]

        return visible_announcements
