import typing as t
from decimal import Decimal
from uuid import UUID

from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja import Body
from ninja.errors import HttpError
from ninja_extra import route

from common.api_controller import api_controller
from common.authentication import I18nJWTAuth, OptionalAuth
from common.schema import ErrorDetail
from common.throttling import WriteThrottle
from events import models, schema
from events.controllers.permissions import CanPurchaseTicket
from events.schema.day_member import DayMemberErrorSchema
from events.service import (
    capacity_waiver,
    day_member_notice,
    discount_code_service,
    ticket_group,
    tier_eligibility,
    waitlist_service,
)
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.event_manager import EventManager, EventUserEligibility

from .base import EventPublicBaseController


class _CancellationResult(t.TypedDict):
    """Raw payload matching ``response=schema.TicketCancellationResponseSchema``.

    Returned as a plain dict rather than a pre-built ``TicketCancellationResponseSchema``:
    ninja always re-validates whatever a route returns against its declared ``response``
    schema, wrapping it in a fresh resolver-aware getter. Handing it an already-built
    ``UserTicketSchema`` would make that revalidation pass run ``UserTicketSchema``'s
    resolvers (``series_pass``, ``payment``, ``pdf_url``, ``pkpass_url``, ``compliance_lines``) against the
    *schema* instance instead of the ``Ticket`` model they expect. A raw dict keeps
    ``ticket`` as the ORM instance all the way to that single validation pass, so the
    resolvers see what they expect.
    """

    ticket: models.Ticket
    refund_amount: Decimal
    currency: str
    refund_status: models.Payment.RefundStatus | None


@api_controller("/events", auth=OptionalAuth(), tags=["Events"])
class EventPublicTicketsController(EventPublicBaseController):
    """Handles ticket tiers and authenticated checkout operations."""

    @route.get(
        "/{uuid:event_id}/tickets/tiers",
        url_name="tier_list",
        response={200: list[schema.EventTicketTierSchema]},
    )
    def list_tiers(self, event_id: UUID) -> list[models.TicketTier]:
        """Get all visible ticket tiers for this event.

        Returns ticket types with pricing, availability, and sales windows. Each tier includes
        a `can_purchase` boolean indicating whether the current user is eligible to buy from it.
        `capacity_waived` is true when the tier or the event is sold out and the viewer's invitation (or
        invitation link, or waitlist offer) still allows one ticket of this tier.
        Tiers the user cannot see at all (e.g. STAFF_ONLY) are excluded entirely.
        """
        event = self.get_one(event_id)
        user = self.maybe_user()
        event_token = self.get_event_token()
        visible_tiers = list(
            models.TicketTier.objects.for_visible_event(event, user, event_token=event_token)
            .select_related("event__organization", "event__city")
            .defer("event__checkboxes")  # ``tier.event`` is replaced below
            .with_venue_and_sector()
            .distinct()
            .order_by("display_order", "name")
        )
        if user and not user.is_anonymous:
            eligible_ids = {tier.id for tier in tier_eligibility.get_eligible_tiers(event, user)}
        else:
            # Anonymous users can only purchase PUBLIC tiers — plus what a granting
            # invitation link for this event unlocks: guest checkout claims it
            # (EventPublicGuestController), so the listing must say so up front.
            eligible_ids = {
                tier.id for tier in visible_tiers if tier_eligibility.anonymous_can_purchase(tier, event, event_token)
            }
        # Computed once and read by TicketTierSchema.resolve_total_available via the shared event.
        remaining = waitlist_service.event_remaining_capacity(event)
        event._remaining_capacity = remaining  # type: ignore[attr-defined]
        waived_ids = capacity_waiver.listing_waived_tier_ids(
            event,
            user,
            [tier for tier in visible_tiers if tier.id in eligible_ids],
            event_is_full=remaining == 0,
            event_token=event_token,
        )
        for_others = day_member_notice.day_member_tier_ids(visible_tiers)
        for tier in visible_tiers:
            tier.day_members_allowed = tier.id in for_others  # type: ignore[attr-defined]
            tier._can_purchase = tier.id in eligible_ids  # type: ignore[attr-defined]
            tier._capacity_waived = tier.id in waived_ids  # type: ignore[attr-defined]
            # Share the one event instance, so the per-event invoicing flag (#1107) loads the org's
            # and venue's cities once, not per tier, without widening the DISTINCT above (#880).
            tier.event = event
        return visible_tiers

    @route.get(
        "/{uuid:event_id}/tickets/{tier_id}/seats",
        url_name="tier_seat_availability",
        response={200: schema.SectorAvailabilitySchema, 404: ErrorDetail},
    )
    def get_tier_seat_availability(self, event_id: UUID, tier_id: UUID) -> schema.SectorAvailabilitySchema:
        """Get available seats for a ticket tier with seat assignment.

        Returns seat availability for tiers that have seat assignment (USER_CHOICE
        or BEST_AVAILABLE mode).
        Useful for displaying a seat map where users can select seats.

        **Returns:**
        - Sector info with shape coordinates and metadata for rendering
        - List of all seats with their availability status (available=True/False)
        - Available/total seat counts

        **Seat Status:**
        - `available=True`: Seat can be selected
        - `available=False`: Already taken by a non-cancelled ticket

        Returns 404 if the tier doesn't have seat assignment (NONE mode) or no sector is assigned.
        """
        from events.service import venue_service

        event = self.get_one(event_id)
        tier = get_object_or_404(
            models.TicketTier.objects.for_user(self.maybe_user()),
            pk=tier_id,
            event=event,
        )

        return venue_service.get_tier_seat_availability(event, tier)

    @route.post(
        "/{uuid:event_id}/checkout",
        url_name="multi_tier_checkout",
        response={
            200: schema.BatchCheckoutResponse,
            400: EventUserEligibility | ErrorDetail | schema.CheckboxErrorSchema | DayMemberErrorSchema,
            404: ErrorDetail,
            # A cart sector deleted during the checkout (#1810), or a changed checkbox.
            409: schema.CheckboxErrorSchema | ErrorDetail,
            # Paid cart for an organizer whose country blocks paid ticketing (EU layer 1).
            422: ErrorDetail,
            429: DayMemberErrorSchema | ErrorDetail,
        },
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
        permissions=[CanPurchaseTicket()],
    )
    def multi_tier_checkout(
        self,
        event_id: UUID,
        payload: schema.MultiTierCheckoutPayload,
    ) -> schema.BatchCheckoutResponse:
        """Purchase tickets spanning multiple tiers of the same event in one cart.

        Each entry in `items` is one tier's slice of the cart: its own tickets, PWYC
        amount (required iff that tier is PWYC), best-available zone and accessible
        seating flag. Every tier must belong to (and be visible in) this event, and the
        whole cart must share one currency and one payment method.

        `discount_code` is validated per group: a code need not discount every tier in
        the cart, only some — but if it matches none of them the request is rejected.

        `note` is an optional plain-text message to the organizer for the whole purchase. It
        needs the event's `accept_rsvp_notes`; without it, a request with a note gets 400.

        Returns 404 if any `tier_id` does not resolve to a tier of this event. On
        eligibility failure, returns 400 with eligibility details explaining what's
        blocking you and what next_step to take.

        **Online tiers:** returns `requires_payment=true` and a `reservation_id`. Call
        `POST /events/reservations/{reservation_id}/checkout-session` next to obtain the
        Stripe `checkout_url`. Free / offline / at-the-door tiers complete here
        (`requires_payment=false`, tickets returned).
        """
        event = get_object_or_404(self.get_queryset(include_past=True), pk=event_id)
        user = self.user()
        tiers = {
            tier.id: tier
            # sector joined up front: assert_sector_capacities walks tier.sector per group
            for tier in models.TicketTier.objects.for_visible_event(event, user)
            .select_related("sector")
            .filter(pk__in=[g.tier_id for g in payload.items])
        }
        if len(tiers) != len({g.tier_id for g in payload.items}):
            raise HttpError(404, str(_("One or more ticket tiers were not found.")))

        manager = EventManager(user, event)
        manager.check_eligibility(raise_on_false=True)

        groups = [
            CartGroup(
                tier=tiers[g.tier_id],
                items=g.tickets,
                pwyc_amount=g.pwyc_amount,
                price_category_id=g.price_category_id,
                accessible_required=g.accessible_required,
                checkboxes=g.checkboxes,
            )
            for g in payload.items
        ]

        # Validate discount code per group; the applicable subset (never the full
        # cart) is threaded into the service so a code scoped to one tier cannot
        # leak a discount onto the rest of the cart (see BatchTicketContext._dc_for).
        dc, valid_tier_ids = None, None
        if payload.discount_code:
            dc, valid_tier_ids = discount_code_service.validate_cart_discount(
                payload.discount_code, event, groups, user
            )
        service = BatchTicketService(
            event,
            user=user,
            groups=groups,
            discount_code=dc,
            discount_valid_tier_ids=valid_tier_ids,
            attribution=payload.attribution,
            checkbox_answers=payload.checkboxes,
            note=payload.note,
        )
        result = service.create_batch(billing_info=payload.billing_info)

        if isinstance(result, tuple):
            tickets, reservation_id = result
            return schema.BatchCheckoutResponse(
                checkout_url=None,
                tickets=[],
                reservation_id=reservation_id,
                requires_payment=True,
            )
        return schema.BatchCheckoutResponse(
            checkout_url=None,
            tickets=[schema.UserTicketSchema.from_orm(t) for t in result if not t.is_group_companion],
            requires_payment=False,
        )

    @route.post(
        "/reservations/{uuid:reservation_id}/checkout-session",
        url_name="checkout_session",
        response={200: schema.CheckoutSessionResponse, 404: ErrorDetail},
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def checkout_session(self, reservation_id: UUID) -> schema.CheckoutSessionResponse:
        """Create the Stripe checkout session for a reservation and return its URL.

        Second step of online checkout (#632): the checkout endpoints reserve
        tickets and return a `reservation_id`; this endpoint creates the Stripe
        session holding no contended DB lock. Idempotent — repeat calls (retry or
        double-submit) reuse the same Stripe session. Returns 404 if the
        reservation is unknown, expired, or not owned by the caller.
        """
        from events.service import stripe_service

        # Ownership: create_batch_session scopes by reservation_id; enforce the
        # caller owns it to stop cross-user session creation.
        if not stripe_service.reservation_owned_by(reservation_id, self.user()):
            raise HttpError(404, str(_("No pending reservation found.")))
        checkout_url = stripe_service.create_batch_session(reservation_id=reservation_id)
        return schema.CheckoutSessionResponse(checkout_url=checkout_url)

    @route.post(
        "/{uuid:event_id}/tickets/vat-preview",
        url_name="vat_preview",
        response={200: schema.VATPreviewResponseSchema},
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def vat_preview(
        self,
        event_id: UUID,
        payload: schema.VATPreviewRequestSchema,
    ) -> schema.VATPreviewResponseSchema:
        """Preview VAT breakdown based on buyer billing info.

        Validates the buyer's VAT ID (via VIES with caching) and calculates
        per-line-item and total VAT breakdown. Used by the frontend to display
        adjusted prices before Stripe checkout.
        """
        from events.service.attendee_vat_service import calculate_vat_preview

        event = self.get_one(event_id)
        result = calculate_vat_preview(
            event,
            payload.billing_info,
            payload.items,
            discount_code=payload.discount_code,
            price_per_ticket=payload.price_per_ticket,
        )

        return schema.VATPreviewResponseSchema(
            vat_id_valid=result.vat_id_valid,
            vat_id_validation_error=result.vat_id_validation_error,
            reverse_charge=result.reverse_charge,
            line_items=[
                schema.VATPreviewLineItemSchema(
                    tier_name=li.tier_name,
                    price_category_name=li.price_category_name,
                    ticket_count=li.ticket_count,
                    unit_price_gross=li.unit_price_gross,
                    unit_price_net=li.unit_price_net,
                    unit_vat=li.unit_vat,
                    vat_rate=li.vat_rate,
                    line_net=li.line_net,
                    line_vat=li.line_vat,
                    line_gross=li.line_gross,
                )
                for li in result.line_items
            ],
            total_net=result.total_net,
            total_vat=result.total_vat,
            total_gross=result.total_gross,
            currency=result.currency,
            virtual_b2c_disclaimer=result.virtual_b2c_disclaimer,
        )

    @route.post(
        "/{uuid:event_id}/tickets/{tier_id}/validate-discount",
        url_name="validate_discount_code",
        response={200: schema.DiscountCodeValidationResponse},
        throttle=WriteThrottle(),
    )
    def validate_discount(
        self,
        event_id: UUID,
        tier_id: UUID,
        payload: schema.DiscountCodeValidationSchema,
    ) -> schema.DiscountCodeValidationResponse:
        """Validate a discount code and preview the discounted price.

        Works for both authenticated and guest users. Does not decrement usage - preview only.
        Returns whether the code is valid and what the discounted price would be.
        """
        event = self.get_one(event_id)
        user = self.maybe_user()
        tier = get_object_or_404(
            models.TicketTier.objects.for_user(user),
            pk=tier_id,
            event=event,
        )

        try:
            return discount_code_service.preview_discount_code(payload.code, event.organization, tier, user)
        except HttpError as e:
            return schema.DiscountCodeValidationResponse(
                valid=False,
                message=str(e.message),
            )

    @route.get(
        "/tickets/{ticket_id}/cancellation-preview",
        url_name="ticket_cancellation_preview",
        response={200: schema.CancellationPreviewSchema},
        auth=I18nJWTAuth(),
    )
    def cancellation_preview(self, ticket_id: UUID) -> schema.CancellationPreviewSchema:
        """Preview the refund the ticket holder would get if they cancelled now.

        Returns 403 if the caller is not the ticket owner.
        When ``can_cancel`` is False, ``reason`` is populated with a stable error code
        that the frontend can use for i18n.
        """
        from django.utils import timezone

        from events.service.cancellation_service import build_cancellation_preview

        ticket = get_object_or_404(models.Ticket.objects.full(), pk=ticket_id)
        user = self.user()
        # A group's preview shows the lead's money (#1770): the caller must own the lead too.
        lead_owned = (
            not ticket.is_group_companion
            or models.Ticket.objects.filter(pk=ticket_group.lead_id(ticket), user=user).exists()
        )
        if ticket.user_id != user.id or not lead_owned:
            raise HttpError(403, str(_("Only the ticket holder can view this preview.")))

        preview = build_cancellation_preview(ticket, timezone.now())
        return schema.CancellationPreviewSchema(
            can_cancel=preview.can_cancel,
            reason=preview.reason,
            refund_amount=preview.refund_amount,
            currency=preview.currency,
            deadline=preview.deadline,
            flat_fee=preview.flat_fee,
            payment_method=models.TicketTier.PaymentMethod(preview.payment_method),
            windows=[
                schema.RefundWindowSchema(
                    refund_percentage=w.refund_percentage,
                    refund_amount=w.refund_amount,
                    effective_until=w.effective_until,
                )
                for w in preview.windows
            ],
            policy_snapshot=(
                schema.RefundPolicySchema.model_validate(preview.policy_snapshot.model_dump())
                if preview.policy_snapshot is not None
                else None
            ),
        )

    @route.post(
        "/tickets/{ticket_id}/cancel",
        url_name="cancel_my_ticket",
        response={
            200: schema.TicketCancellationResponseSchema,
            409: schema.CancellationBlockedErrorSchema,
            502: ErrorDetail,
        },
        auth=I18nJWTAuth(),
        throttle=WriteThrottle(),
    )
    def cancel_my_ticket(
        self,
        ticket_id: UUID,
        payload: t.Annotated[schema.TicketCancellationRequestSchema | None, Body(None)] = None,
    ) -> t.Any:
        """Ticket-holder-initiated cancellation with automatic Stripe refund where applicable.

        Returns 200 with ``TicketCancellationResponseSchema`` on success, 403 if caller
        is not the ticket owner, 409 with a stable error code if the ticket cannot be
        cancelled (already cancelled, event started, cancellation disabled on tier, etc.),
        or 502 if a Stripe refund request fails.
        """
        from django.utils import timezone

        from events.service.cancellation_service import (
            CancellationBlocked,
            CancellationNotOwner,
            StripeRefundFailed,
            cancel_ticket_by_user,
        )

        ticket = get_object_or_404(models.Ticket.objects.full(), pk=ticket_id)
        user = self.user()

        try:
            result = cancel_ticket_by_user(
                ticket=ticket,
                user=user,
                reason=(payload.reason if payload else None) or "",
                now=timezone.now(),
            )
        except CancellationNotOwner as exc:
            raise HttpError(403, str(_("Only the ticket holder can cancel this ticket."))) from exc
        except CancellationBlocked as exc:
            return 409, schema.CancellationBlockedErrorSchema(
                code=exc.reason,
                detail=str(exc.reason.label),
            )
        except StripeRefundFailed as exc:
            raise HttpError(502, str(_("Refund failed. Please try again later."))) from exc

        fresh = ticket_group.lead_with_members(result.ticket)
        cancellation_result: _CancellationResult = {
            "ticket": fresh,
            "refund_amount": result.refund_amount,
            "currency": result.currency,
            "refund_status": (models.Payment.RefundStatus(result.refund_status) if result.refund_status else None),
        }
        return cancellation_result
