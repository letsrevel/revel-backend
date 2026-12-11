import typing as t
from uuid import UUID

from django.db.models import QuerySet
from ninja import File, Header
from ninja.files import UploadedFile
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.concurrency import etag_for
from common.controllers import UserAwareController
from common.models import Tag
from common.schema import ErrorDetail, PreconditionFailedSchema, TagSchema, ValidationErrorResponse
from common.service.upload_service import safe_save_uploaded_file
from common.throttling import WriteThrottle
from common.thumbnails.service import delete_image_with_derivatives
from events import models, schema
from events.service import event_series_service, faq_service, update_db_instance
from oauth.permissions import RequireScope

from .permissions import EventSeriesPermission


@api_controller(
    "/event-series-admin/{series_id}",
    auth=ScopedJWTAuth(),
    permissions=[RequireScope("org:read"), EventSeriesPermission("edit_event_series")],
    tags=["Event Series Admin"],
    throttle=WriteThrottle(),
)
class EventSeriesAdminController(UserAwareController):
    def get_queryset(self) -> QuerySet[models.EventSeries]:
        """Get the queryset of event series visible to the current user."""
        return models.EventSeries.objects.for_user(self.user())

    def get_one(self, series_id: UUID) -> models.EventSeries:
        """Wrapper helper."""
        return t.cast(models.EventSeries, self.get_object_or_exception(self.get_queryset(), pk=series_id))

    @route.put(
        "/",
        url_name="edit_event_series",
        response={200: schema.EventSeriesRetrieveSchema, 400: ValidationErrorResponse},
    )
    def update_event_series(self, series_id: UUID, payload: schema.EventSeriesEditSchema) -> models.EventSeries:
        """Update event series details (admin only).

        Modify series name, description, or settings. Requires 'edit_event_series' permission
        (organization staff/owners). Changes apply to the series but not individual events.
        """
        series = self.get_one(series_id)
        return update_db_instance(series, payload)

    @route.put(
        "/faq",
        url_name="update_event_series_faq",
        response={200: schema.EventSeriesRetrieveSchema, 400: ValidationErrorResponse, 412: PreconditionFailedSchema},
    )
    def update_event_series_faq(
        self,
        series_id: UUID,
        payload: schema.FaqUpdateSchema,
        if_match: t.Annotated[str | None, Header(alias="If-Match")] = None,
    ) -> models.EventSeries:
        """Replace this series' FAQ list with the provided entries.

        Full-array replace: the supplied ``entries`` list becomes the new FAQ, in the given order. An empty
        list clears it. At most 50 entries. The answer is markdown and is sanitized.

        An optional ``If-Match`` header holds the ``ETag`` of the last read. If the series changed since, the
        route returns 412 with code ``precondition_failed`` and writes nothing. Without the header, there is
        no check. The response carries the new ``ETag``.
        """
        series = faq_service.replace_faq(self.get_one(series_id), payload.entries, if_match=if_match)
        self.context.response["ETag"] = etag_for(series)  # type: ignore[union-attr,index]
        return series

    @route.delete(
        "/",
        url_name="delete_event_series",
        response={204: None, 409: ErrorDetail},
        permissions=[RequireScope("org:read"), EventSeriesPermission("delete_event_series")],
    )
    def delete_event_series(self, series_id: UUID) -> tuple[int, None]:
        """Permanently delete an event series (admin only).

        Removes the series and, by cascade, its events and their tickets. The open Stripe
        Checkout sessions of their pending checkouts are expired.
        409s if an event of the series has an issued ticket (active, checked in or cancelled):
        cancel those events instead. 409s if an event of the series has not ended and has a yes or maybe RSVP:
        cancel those events instead. 409s if any of the series' passes has a held-pass record (even a cancelled
        one): such a series cannot be deleted, cancel its events instead. A discount code limited only to the
        series, its events or their tiers is deactivated. Requires 'delete_event_series' permission
        (typically organization owners only).
        """
        series = self.get_one(series_id)
        event_series_service.delete_event_series(series)
        return 204, None

    @route.post(
        "/upload-logo",
        url_name="event_series_upload_logo",
        response=schema.EventSeriesRetrieveSchema,
    )
    def upload_logo(self, series_id: UUID, logo: File[UploadedFile]) -> models.EventSeries:
        """Upload a logo image for the event series (admin only).

        Replaces the existing logo. File is scanned for malware before saving. Requires
        'edit_event_series' permission.
        """
        series = self.get_one(series_id)
        series = safe_save_uploaded_file(instance=series, field="logo", file=logo, uploader=self.user())
        return series

    @route.post(
        "/upload-cover-art",
        url_name="event_series_upload_cover_art",
        response=schema.EventSeriesRetrieveSchema,
    )
    def upload_cover_art(self, series_id: UUID, cover_art: File[UploadedFile]) -> models.EventSeries:
        """Upload cover art/banner image for the event series (admin only).

        Replaces the existing cover art. File is scanned for malware before saving. Requires
        'edit_event_series' permission.
        """
        series = self.get_one(series_id)
        series = safe_save_uploaded_file(instance=series, field="cover_art", file=cover_art, uploader=self.user())
        return series

    @route.delete(
        "/delete-logo",
        url_name="event_series_delete_logo",
        response={204: None},
    )
    def delete_logo(self, series_id: UUID) -> tuple[int, None]:
        """Delete logo and its derivatives from event series (admin only).

        Removes the logo image and thumbnails. Requires 'edit_event_series' permission.
        """
        series = self.get_one(series_id)
        delete_image_with_derivatives(series, "logo")
        return 204, None

    @route.delete(
        "/delete-cover-art",
        url_name="event_series_delete_cover_art",
        response={204: None},
    )
    def delete_cover_art(self, series_id: UUID) -> tuple[int, None]:
        """Delete cover art and its derivatives from event series (admin only).

        Removes the cover art image and thumbnails. Requires 'edit_event_series' permission.
        """
        series = self.get_one(series_id)
        delete_image_with_derivatives(series, "cover_art")
        return 204, None

    @route.post(
        "/tags",
        url_name="add_event_series_tags",
        response=list[TagSchema],
    )
    def add_tags(self, series_id: UUID, payload: schema.TagUpdateSchema) -> list[Tag]:
        """Add tags to categorize the event series (admin only).

        Tags help users discover series through filtering and search. Returns the updated tag list.
        Requires 'edit_event_series' permission.
        """
        event_series = self.get_one(series_id)
        event_series.tags_manager.add(*payload.tags)
        return event_series.tags_manager.all()

    @route.delete(
        "/tags",
        url_name="clear_event_series_tags",
        response={204: None},
    )
    def clear_tags(self, series_id: UUID) -> tuple[int, None]:
        """Remove all tags from the event series (admin only).

        Clears all categorization tags. Requires 'edit_event_series' permission.
        """
        event_series = self.get_one(series_id)
        event_series.tags_manager.clear()
        return 204, None

    @route.post(
        "/tags/remove",
        url_name="remove_event_series_tags",
        response=list[TagSchema],
    )
    def remove_tags(self, series_id: UUID, payload: schema.TagUpdateSchema) -> list[Tag]:
        """Remove specific tags from the event series (admin only).

        Removes only the specified tags, keeping others. Returns the updated tag list. Requires
        'edit_event_series' permission.
        """
        event_series = self.get_one(series_id)
        event_series.tags_manager.remove(*payload.tags)
        return event_series.tags_manager.all()
