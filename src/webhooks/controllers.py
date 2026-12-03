"""Account endpoint for the attendee name objection (#1683). Session-only: app tokens cannot reach it."""

from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.controllers import UserAwareController
from common.throttling import UserDefaultThrottle, WriteThrottle
from webhooks import schema
from webhooks.service import attendee_names


@api_controller("/me", auth=I18nJWTAuth(), tags=["Account"], throttle=UserDefaultThrottle())
class AttendeeNameSharingController(UserAwareController):
    """Let a user object to organizations receiving their name in webhook messages."""

    @route.get(
        "/attendee-name-sharing",
        url_name="get_attendee_name_sharing",
        response=schema.AttendeeNameSharingSchema,
    )
    def get_sharing(self) -> schema.AttendeeNameSharingSchema:
        """Get whether organizations may receive your name in webhook messages."""
        return schema.AttendeeNameSharingSchema(shared=attendee_names.is_sharing_names(self.user()))

    @route.put(
        "/attendee-name-sharing",
        url_name="set_attendee_name_sharing",
        response=schema.AttendeeNameSharingSchema,
        throttle=WriteThrottle(),
    )
    def set_sharing(self, payload: schema.AttendeeNameSharingSchema) -> schema.AttendeeNameSharingSchema:
        """Set whether organizations may receive your name. False is an objection: no name is sent."""
        return schema.AttendeeNameSharingSchema(shared=attendee_names.set_sharing_names(self.user(), payload.shared))
