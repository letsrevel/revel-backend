import typing as t
from uuid import UUID

from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra import route

from accounts.service.turnstile import verify_turnstile_request
from common.api_controller import api_controller
from common.authentication import OptionalAuth
from common.client_ip import get_client_ip
from common.schema import ErrorDetail
from common.throttling import WriteThrottle
from events import models, schema
from events.schema.day_member import DayMemberErrorSchema
from events.service import day_member_bans
from events.service import guest as guest_service
from events.service.batch_ticket_service import CartGroup
from events.service.event_manager import EventUserEligibility
from events.service.guest_hold_session import resolve_request_guest_hold

from .base import EventPublicBaseController


@api_controller("/events", auth=OptionalAuth(), tags=["Events"])
class EventPublicGuestController(EventPublicBaseController):
    """Handles guest user (unauthenticated) checkout and RSVP operations."""

    def _resolve_guest_session(self) -> str | None:
        """Resolve the guest hold (``X-Guest-Hold`` header, then cookie), if valid (seat holds are owned by it)."""
        hold = resolve_request_guest_hold(self.context.request)  # type: ignore[arg-type,union-attr]
        return hold.session_id if hold else None

    def _verify_turnstile(self, token: str | None) -> None:
        """Verify the Turnstile token (no-op when bot protection isn't configured)."""
        verify_turnstile_request(token, t.cast(HttpRequest, self.context.request))  # type: ignore[union-attr]

    @route.post(
        "/{uuid:event_id}/rsvp/{answer}/public",
        url_name="guest_rsvp",
        response={
            200: schema.GuestActionResponseSchema,
            400: EventUserEligibility | ErrorDetail | schema.GuestActionErrorSchema | schema.CheckboxErrorSchema,
            409: schema.CheckboxErrorSchema,
        },
        throttle=WriteThrottle(),
    )
    def guest_rsvp(
        self, event_id: UUID, answer: models.EventRSVP.RsvpStatus, payload: schema.GuestRSVPRequestSchema
    ) -> schema.GuestActionResponseSchema:
        """RSVP to an event without authentication (guest user).

        Creates or updates a guest user and sends a confirmation email. The RSVP is created only
        after the user confirms via the email link. Requires event.can_attend_without_login=True.
        Returns 400 if event doesn't allow guest access, if it needs a ticket, if a "yes" is not
        allowed (with details explaining what's blocking you) or if a non-guest account exists with
        the provided email. A guest who said yes can always change to "no" or "maybe". For those
        two answers, a request that the rules refuse gets the same 200 as an accepted one, and the
        email goes out only when the answer can be saved. Accepts an optional plain-text ``note``
        (max 500 chars) when the event has ``accept_rsvp_notes`` enabled; the note is applied when
        the RSVP is confirmed via the email link.
        Optional ``pronouns`` go to a new guest account; an existing one never changes.

        Send an invitation link's token as ``X-Event-Token`` (or ``?et=``) and the rules are checked
        as if the guest had accepted it on the join page. This is how a guest passes a private
        event's invitation gate. On a full event, a "yes" needs a link that may exceed capacity; a
        personal invitation does not count here. The click on the email link uses the invitation
        link, and a link that ended before the click no longer counts.

        An unknown or hidden event, also one behind an invitation link that has ended, gives 404 or 410 for
        "yes". For "no" and "maybe" it gives the same 200 as an accepted request, for every address and with or
        without a note. The email then goes out only to a guest who said yes to that event.

        When bot protection is configured, a valid `turnstile_token` is required (400 otherwise).
        """
        self.ensure_not_authenticated()
        if answer == models.EventRSVP.RsvpStatus.YES:
            event: models.Event | None = self.get_one(event_id)
        else:
            event = self.get_queryset(include_past=True).with_organization().filter(pk=event_id).first()
        # After the cheap lookups: don't spend a Cloudflare round trip (or the single-use token) on a 404.
        self._verify_turnstile(payload.turnstile_token)
        if event is None:
            return guest_service.handle_unreachable_guest_rsvp(event_id, answer, payload.email, note=payload.note)
        return guest_service.handle_guest_rsvp(
            event,
            answer,
            payload.email,
            payload.first_name,
            payload.last_name,
            note=payload.note,
            event_token=self.get_event_token(),
            checkbox_answers=payload.checkboxes,
            pronouns=payload.pronouns,
        )

    @route.post(
        "/{uuid:event_id}/checkout/public",
        url_name="guest_multi_tier_checkout",
        response={
            200: schema.GuestCheckoutResponseSchema,
            400: EventUserEligibility
            | ErrorDetail
            | schema.GuestActionErrorSchema
            | schema.CheckboxErrorSchema
            | DayMemberErrorSchema,
            404: ErrorDetail,
            # A cart sector deleted during the checkout (#1810), or a changed checkbox.
            409: schema.CheckboxErrorSchema | ErrorDetail,
            422: ErrorDetail,
            429: DayMemberErrorSchema | ErrorDetail,
        },
        throttle=WriteThrottle(),
    )
    def guest_multi_tier_checkout(
        self, event_id: UUID, payload: schema.GuestMultiTierCheckoutPayload
    ) -> schema.GuestCheckoutResponseSchema:
        """Purchase tickets spanning multiple tiers of the same event, without authentication.

        The guest mirror of `POST /events/{event_id}/checkout` (#846): each entry in
        `items` is one tier's slice of the cart — its own tickets, PWYC amount
        (required iff that tier is PWYC), best-available zone and accessible seating
        flag. Every tier must belong to (and be visible in) this event, and the whole
        cart must share one currency and one payment method.

        `discount_code` is validated per group: a code need not discount every tier in
        the cart, only some — but if it matches none of them the request is rejected.

        `note` is an optional plain-text message to the organizer for the whole purchase. It
        needs the event's `accept_rsvp_notes`; without it, a request with a note gets 400.
        `pronouns` are optional: a new guest account gets them (an existing one never changes),
        and they are saved on the guest's own ticket.

        Returns 404 if any `tier_id` does not resolve to a tier of this event. Returns
        400 if event doesn't allow guest access, if a non-guest account exists with the
        email, or on eligibility failure (with details explaining what's blocking you).

        **Online tiers:** returns `requires_payment=true` and a `reservation_id`. Call
        `POST /events/reservations/{reservation_id}/checkout-session/public` next to
        obtain the Stripe `checkout_url`. Free / offline / at-the-door tiers complete
        here (`requires_payment=false`, email confirmation sent). On an event with
        `accept_guest_questionnaires` and a questionnaire, an online cart also gets the email first. An
        invitation link that waives the questionnaire removes this step for a cart that costs something. The
        confirmation returns the `reservation_id` of such a cart. A cart with a zero total gets its tickets there.

        Every cart is checked before the email: 429 if a tier is sold out, 400 if the event is
        full (with details), over a per-person limit or if a seat is sold, 409 if another buyer holds
        the seat. The confirmation checks again, and also counts the tickets the guest already holds
        and the earlier uses of the discount code. Only an invitation link in the request that may exceed capacity
        gives the one ticket over the limit here; a personal invitation does not count.

        **Invitation links:** send the link's token as ``X-Event-Token`` (or ``?et=``) and the
        rules are checked as if the guest had accepted it on the join page. This is how a guest buys
        from an invited-only tier. A cart that gets the email uses the link at the click, and a link
        that ended before the click no longer counts. A cart that reserves here uses it here.
        Returns 403 if a tier's `purchasable_by` rule or sale window rejects the buyer.

        When bot protection is configured, a valid `turnstile_token` is required (400 otherwise).
        """
        self.ensure_not_authenticated()
        event = self.get_one(event_id)
        tiers = {
            tier.id: tier
            # sector joined up front: assert_sector_capacities walks tier.sector per group
            for tier in models.TicketTier.objects.for_visible_event(
                event, self.maybe_user(), event_token=self.get_event_token()
            )
            .select_related("sector")
            .filter(pk__in=[g.tier_id for g in payload.items])
        }
        if len(tiers) != len({g.tier_id for g in payload.items}):
            raise HttpError(404, str(_("One or more ticket tiers were not found.")))
        self._verify_turnstile(payload.turnstile_token)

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
        # handle_guest_ticket_checkout owns the discount code string: it must run
        # the guest-access gate before creating a guest user, and the eligibility
        # check before validating the code (#846 review fix) — see its docstring.
        with day_member_bans.from_client(get_client_ip(self.context.request)):  # type: ignore[union-attr,arg-type]
            return guest_service.handle_guest_ticket_checkout(
                event,
                groups,
                payload.email,
                payload.first_name,
                payload.last_name,
                discount_code=payload.discount_code,
                billing_info=payload.billing_info,
                guest_session=self._resolve_guest_session(),
                event_token=self.get_event_token(),
                attribution=payload.attribution,
                checkbox_answers=payload.checkboxes,
                note=payload.note,
                pronouns=payload.pronouns,
            )

    @route.post(
        "/reservations/{uuid:reservation_id}/checkout-session/public",
        url_name="guest_checkout_session",
        response={200: schema.CheckoutSessionResponse, 404: ErrorDetail},
        throttle=WriteThrottle(),
    )
    def guest_checkout_session(self, reservation_id: UUID) -> schema.CheckoutSessionResponse:
        """Create the Stripe checkout session for a guest reservation (#632).

        Second step of guest online checkout. The `reservation_id` is an
        unguessable bearer handle returned by the guest checkout endpoints.
        Idempotent; returns 404 if unknown/expired.
        """
        from events.service import stripe_service

        # The bearer handle only unlocks guest-originated reservations: an
        # authenticated user's reservation must not be redeemable on this
        # unauthenticated route (its own endpoint enforces ownership).
        if not stripe_service.reservation_owned_by(reservation_id, None):
            raise HttpError(404, str(_("No pending reservation found.")))
        return schema.CheckoutSessionResponse(
            checkout_url=stripe_service.create_batch_session(reservation_id=reservation_id)
        )
