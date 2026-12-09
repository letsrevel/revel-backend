import typing as t
from uuid import UUID

from django.db.models import QuerySet

from common.concurrency import etag_for
from common.controllers import UserAwareController
from events import models


class EventAdminBaseController(UserAwareController):
    """Base controller for event admin endpoints.

    Provides common methods for retrieving event querysets and instances.
    Subclasses should be decorated with @api_controller to register routes.
    """

    def get_queryset(self) -> QuerySet[models.Event]:
        """Get the queryset based on the user."""
        # city / venue__city feed Event.effective_vat_country, read by
        # EventDetailSchema's VAT-country resolvers (#869).
        return models.Event.objects.for_user(self.user(), include_past=True).select_related(
            "city", "venue__city", "organization__city"
        )

    def get_one(self, event_id: UUID) -> models.Event:
        """Wrapper helper."""
        return t.cast(models.Event, self.get_object_or_exception(self.get_queryset(), pk=event_id))

    def _with_etag(self, event: models.Event, *, reload: bool = False) -> models.Event:
        """Send the current ETag of the event on the response, and return the event (#1777).

        Every route that returns or changes an event sends it, so the client can chain a second write
        without a false 412.

        Args:
            event: The event to return.
            reload: Read the row again first. Use it after a partial save of an instance that was loaded
                without a lock: another editor's change between the load and the save is then in the body
                too, so the body and the tag come from the same row.
        """
        if reload:
            # Through the controller queryset, so the select_related relations stay loaded.
            event.refresh_from_db(from_queryset=self.get_queryset())
        self.context.response["ETag"] = etag_for(event)  # type: ignore[union-attr,index]
        return event
