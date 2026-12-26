from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.schema import ErrorDetail
from common.throttling import WriteThrottle
from events import models, schema
from events.controllers.permissions import EventPermission
from events.service.banned_buyers import with_holder_banned
from events.service.batch_ticket_service.eligibility import assert_event_sells_tickets
from events.service.holder_visibility import annotate_holder_known
from events.service.seating import box_office
from events.service.seating import overrides as overrides_service
from events.service.ways_in import assert_staff_can_issue
from oauth.permissions import RequireScope

from .base import EventAdminBaseController


@api_controller(
    "/event-admin/{event_id}",
    auth=ScopedJWTAuth(),
    permissions=[RequireScope("org:read"), EventPermission("manage_tickets")],
    tags=["Event Admin"],
    throttle=WriteThrottle(),
)
class EventAdminSeatingController(EventAdminBaseController):
    """Box-office seat overrides, door sales/comps, and reseat."""

    @route.put(
        "/seating/overrides",
        url_name="event_seating_overrides",
        response=schema.SeatOverridesResponse,
    )
    def apply_overrides(self, event_id: UUID, payload: schema.SeatOverridesRequest) -> schema.SeatOverridesResponse:
        """Bulk-apply seat overrides for this event.

        Seats in ``set`` are held/killed (upsert); ``release_seat_ids`` clear their
        override. Seats holding a live ticket on this event are rejected per-seat
        (into ``rejected``), never the whole batch.
        """
        event = self.get_one(event_id)
        return overrides_service.apply_overrides(
            event,
            set_items=[(i.seat_id, i.status.value, i.reason) for i in payload.set],
            release_seat_ids=payload.release_seat_ids,
        )

    @route.post(
        "/seating/sell",
        url_name="event_seating_sell",
        response={
            200: schema.StaffIssuedTicketSchema,
            400: schema.InvitationRequiredErrorSchema | schema.GuestActionErrorSchema | ErrorDetail,
        },
    )
    def box_office_sell(self, event_id: UUID, payload: schema.BoxOfficeSellRequest) -> models.Ticket:
        """Door sale / comp: issue an ACTIVE ticket directly on a seat.

        The recipient is an email or an existing ``user_id``. An email reuses a
        registered account only when its address is verified, otherwise a guest
        (400 ``guest_account_exists`` for an unverified registered address). A
        ``user_id`` must already have standing with the organization (400
        ``invitation_required``). The response shows the recipient as staff supplied
        them (email and typed name) unless the account acted toward the organization
        itself. A box-office HELD override on the seat is released as
        part of the sale; a KILLED seat is rejected.

        A cancelled or finished event answers 400; a draft or closed event is allowed. When the
        recipient is banned from the organization the sale stands, and ``holder_banned`` is true.
        """
        event = self.get_one(event_id)
        tier = get_object_or_404(models.TicketTier, pk=payload.tier_id, event=event)
        # Before resolve_recipient, which can create a guest; sell checks the locked event again.
        assert_event_sells_tickets(event)
        assert_staff_can_issue(event)
        # One block, so a sale that is refused keeps no new guest.
        with transaction.atomic():
            recipient = box_office.resolve_recipient(
                event.organization, payload.email, payload.user_id, payload.first_name, payload.last_name
            )
            ticket = box_office.sell(
                event,
                tier,
                seat_id=payload.seat_id,
                payment_method=payload.payment_method,
                recipient=recipient,
                guest_name=payload.guest_name,
                first_name=payload.first_name,
                last_name=payload.last_name,
            )
        sold = annotate_holder_known(models.Ticket.objects.full().with_membership_record(), event.organization_id).get(
            pk=ticket.pk
        )
        return with_holder_banned(sold, event.organization)

    @route.post(
        "/seating/reseat",
        url_name="event_seating_reseat",
        response=schema.AdminTicketSchema,
    )
    def box_office_reseat(self, event_id: UUID, payload: schema.BoxOfficeReseatRequest) -> models.Ticket:
        """Move a PENDING/ACTIVE ticket to another free seat in the same price category."""
        event = self.get_one(event_id)
        ticket = box_office.reseat(event, ticket_id=payload.ticket_id, target_seat_id=payload.target_seat_id)
        return annotate_holder_known(models.Ticket.objects.full().with_membership_record(), event.organization_id).get(
            pk=ticket.pk
        )
