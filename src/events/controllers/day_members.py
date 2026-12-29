"""Day memberships for other people: the pages behind the emailed links and the organizer notice (#2072)."""

import functools
import typing as t
from uuid import UUID

from django.http import HttpRequest, HttpResponseBase
from ninja.decorators import decorate_view
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth
from common.controllers import UserAwareController
from common.schema import ErrorDetail
from common.throttling import DayMemberPageThrottle, UserDefaultThrottle, WriteThrottle
from events.controllers.event_admin.base import EventAdminBaseController
from events.controllers.permissions import EventPermission
from events.schema.day_member import (
    DayMemberErrorSchema,
    DayMemberInput,
    DayMemberNoticeSchema,
    DayMemberPassSchema,
    DayMemberTicketSchema,
    DayMemberTicketsSchema,
)
from events.service import day_member_copy, day_member_page


def _no_store(view: t.Callable[..., HttpResponseBase]) -> t.Callable[..., HttpResponseBase]:
    """No cache keeps an answer of the link pages. It wraps the whole operation, so errors get it too."""

    @functools.wraps(view)
    def wrapped(request: HttpRequest, **kwargs: t.Any) -> HttpResponseBase:
        response = view(request, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    return wrapped


@api_controller("/day-member-pass", auth=None, tags=["Day Members"])
class DayMemberPassController(UserAwareController):
    """The page of the person whom a ticket was bought for. The signed token is the only access."""

    @route.get(
        "",
        url_name="get_day_member_pass",
        response={200: DayMemberPassSchema, 404: ErrorDetail},
        throttle=DayMemberPageThrottle(),
    )
    @decorate_view(_no_store)
    def get_pass(self, token: str) -> DayMemberPassSchema:
        """Show the ticket, the stored data and the texts. It changes nothing: mail scanners open links."""
        return day_member_page.person_page(token)

    @route.delete(
        "",
        url_name="delete_day_member_data",
        response={204: None, 404: ErrorDetail, 409: DayMemberErrorSchema},
        throttle=WriteThrottle(),
    )
    @decorate_view(_no_store)
    def delete_data(self, token: str) -> tuple[int, None]:
        """Delete the person's name and email. Also 204 when they are already deleted; 409 after the check-in."""
        day_member_page.delete_by_link(token)
        return 204, None


@api_controller("/day-member-tickets", auth=None, tags=["Day Members"])
class DayMemberTicketsController(UserAwareController):
    """The page of a buyer without a login. The signed token is the only access."""

    @route.get(
        "",
        url_name="get_day_member_tickets",
        response={200: DayMemberTicketsSchema, 404: ErrorDetail},
        throttle=DayMemberPageThrottle(),
    )
    @decorate_view(_no_store)
    def get_tickets(self, token: str) -> DayMemberTicketsSchema:
        """List the buyer's tickets for other people of one event."""
        return day_member_page.buyer_page(token)

    @route.put(
        "/{ticket_id}",
        url_name="set_day_member_by_token",
        response={
            200: DayMemberTicketSchema,
            400: DayMemberErrorSchema,
            404: ErrorDetail,
            409: DayMemberErrorSchema,
            429: DayMemberErrorSchema,
        },
        throttle=WriteThrottle(),
    )
    @decorate_view(_no_store)
    def set_person(self, ticket_id: UUID, token: str, payload: DayMemberInput) -> DayMemberTicketSchema:
        """Enter another person, or correct the data. A new name or email sends one new email."""
        return day_member_page.change_person_by_link(token, ticket_id, payload.full_name, payload.email)


@api_controller(
    "/event-admin/{event_id}",
    auth=I18nJWTAuth(),  # session only: an app cannot confirm the notice for the organizer
    permissions=[EventPermission("manage_tickets")],
    tags=["Event Admin"],
    throttle=WriteThrottle(),
)
class EventAdminDayMembersController(EventAdminBaseController):
    """The organizer notice about buying for other people."""

    @route.get(
        "/day-member-notice",
        url_name="get_day_member_notice",
        response=DayMemberNoticeSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_notice(self, event_id: UUID) -> DayMemberNoticeSchema:
        """The current notice. Send its version with the tier to confirm it."""
        self.get_one(event_id)
        return DayMemberNoticeSchema(version=day_member_copy.NOTICE_VERSION, text=day_member_copy.notice_text())
