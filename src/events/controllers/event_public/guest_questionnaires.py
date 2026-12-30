import typing as t
from uuid import UUID

from django.http import HttpRequest
from ninja.decorators import decorate_view
from ninja_extra import route

from accounts.service.turnstile import verify_turnstile_request
from common.api_controller import api_controller
from common.authentication import OptionalAuth
from common.cache_control import no_store
from common.controllers import UserAwareController
from common.schema import ErrorDetail
from common.throttling import GuestAnswersPageThrottle, WriteThrottle
from events import schema
from events.service import guest_questionnaires

from .base import EventPublicBaseController


@api_controller("/events", auth=OptionalAuth(), tags=["Events"])
class EventPublicGuestQuestionnaireController(EventPublicBaseController):
    """Admission questionnaires of an event for guests without an account."""

    @route.get(
        "/{uuid:event_id}/questionnaires/public",
        url_name="list_guest_questionnaires",
        response=schema.GuestQuestionnaireListSchema,
    )
    def list_guest_questionnaires(self, event_id: UUID) -> schema.GuestQuestionnaireListSchema:
        """List the admission questionnaires of the event.

        ``open`` tells you if a guest can send answers now. An unknown or hidden event gives 404.
        An invitation link that has ended gives 410.
        """
        event = self.get_one(event_id)
        return guest_questionnaires.list_for_event(event, event_token=self.get_event_token())

    @route.post(
        "/{uuid:event_id}/questionnaires/public",
        url_name="submit_guest_questionnaires",
        response={
            200: schema.GuestActionResponseSchema,
            400: schema.GuestQuestionnaireErrorSchema | schema.GuestActionErrorSchema | ErrorDetail,
        },
        throttle=WriteThrottle(),
    )
    def submit_guest_questionnaires(
        self, event_id: UUID, payload: schema.GuestQuestionnaireRequestSchema
    ) -> schema.GuestActionResponseSchema:
        """Send your answers without an account.

        You get an email. Your answers are submitted after you confirm them with the link in that email.
        Send an invitation link's token as ``X-Event-Token`` (or ``?et=``) for a private event.
        When bot protection is configured, send a valid ``turnstile_token``.
        """
        self.ensure_not_authenticated()
        event = self.get_one(event_id)
        # After the cheap lookup: do not use the single-use token on a 404.
        verify_turnstile_request(
            payload.turnstile_token,
            t.cast(HttpRequest, self.context.request),  # type: ignore[union-attr]
        )
        return guest_questionnaires.request_submission(event, payload, event_token=self.get_event_token())


@api_controller("/guest-questionnaires", auth=None, tags=["Events"])
class GuestQuestionnaireLinkController(UserAwareController):
    """The routes behind the guest email links. The signed token is the only access."""

    @route.post(
        "/confirm",
        url_name="confirm_guest_questionnaires",
        response={
            200: schema.GuestQuestionnaireConfirmedSchema,
            400: schema.GuestQuestionnaireErrorSchema | schema.GuestActionErrorSchema | ErrorDetail,
        },
        throttle=WriteThrottle(),
    )
    @decorate_view(no_store)
    def confirm_guest_questionnaires(
        self, payload: schema.GuestTokenSchema
    ) -> schema.GuestQuestionnaireConfirmedSchema:
        """Confirm your answers with the token from the email. This submits them."""
        return guest_questionnaires.confirm(payload.token)

    @route.get(
        "/answers",
        url_name="get_guest_answers",
        response={200: schema.GuestAnswersPageSchema, 404: ErrorDetail},
        throttle=GuestAnswersPageThrottle(),
    )
    @decorate_view(no_store)
    def get_guest_answers(self, token: str) -> schema.GuestAnswersPageSchema:
        """Show the state of your answers. It changes nothing."""
        return guest_questionnaires.answers_page(token)

    @route.delete(
        "/answers",
        url_name="delete_guest_answers",
        response={204: None, 404: ErrorDetail},
        throttle=WriteThrottle(),
    )
    @decorate_view(no_store)
    def delete_guest_answers(self, token: str) -> tuple[int, None]:
        """Delete your answers."""
        guest_questionnaires.delete_answers(token)
        return 204, None
