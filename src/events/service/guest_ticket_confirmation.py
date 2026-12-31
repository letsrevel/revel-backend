"""The click on the emailed link of a guest cart: it creates the tickets, or reserves a cart that is paid online."""

import typing as t
from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.jwt import check_blacklist, consume_one_shot_token
from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from events import models, schema
from events.exceptions import GuestAccountExistsError, GuestCartExpiredError
from events.service import day_member_guest_store as person_store
from events.service import discount_code_service, guest_cart_store, guest_checkbox_service, stripe_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.event_manager import EventManager
from events.service.guest_links import claim_carried_link

if t.TYPE_CHECKING:
    from events.service.attendee_vat_service import BuyerVATContext


def _reservation_response(reservation_id: UUID) -> schema.BatchCheckoutResponse:
    """The answer to a click whose cart waits for the payment."""
    return schema.BatchCheckoutResponse(
        checkout_url=None, tickets=[], reservation_id=reservation_id, requires_payment=True
    )


def _is_used(jti: str) -> bool:
    """Whether an earlier click used up the token."""
    try:
        check_blacklist(jti)
    except HttpError:
        return True
    return False


def _answer_of_earlier_click(payload: schema.GuestTicketJWTPayloadSchema) -> schema.BatchCheckoutResponse | None:
    """What an earlier click on the link of a stored cart (#2118) leaves for this one.

    An expired link gets the same answers, and never None: only a link that is still valid can take a place.

    Args:
        payload: The payload of the token in the link.

    Returns:
        The reservation of the earlier click while the guest can still pay it. None when the link was not used and
        is still valid.

    Raises:
        HttpError: 401 if the link was used and the guest has a ticket from it.
        GuestCartExpiredError: The link is expired, or its reservation ended without a ticket.
    """
    # Read this first. When it is set, the earlier click has committed, so the queries below see what it made.
    used = _is_used(payload.jti)
    reservation_id = guest_cart_store.live_reservation(payload)
    if reservation_id is not None:
        return _reservation_response(reservation_id)
    if guest_cart_store.has_ticket(payload):
        raise HttpError(401, str(_("Token is blacklisted.")))  # as for every used link
    if used or payload.exp <= timezone.now():
        raise GuestCartExpiredError()
    return None


def _lock_guest(user: RevelUser) -> None:
    """Lock the account row, and refuse a guest who got a full account since ``user`` was loaded."""
    lock_account_for_checkout(user)
    user.refresh_from_db(fields=["guest"])
    if not user.guest:
        raise GuestAccountExistsError()


@transaction.atomic
def confirm_guest_tickets(
    token: str, payload: schema.GuestTicketJWTPayloadSchema, user: RevelUser, guest_session: str | None
) -> schema.BatchCheckoutResponse:
    """Create the tickets of a confirmed guest cart, or reserve them when the cart is paid online.

    A stored cart (#2118) answers a repeated click with the reservation of the first one, so a guest who loses the
    page can still pay.

    Args:
        token: The token of the emailed link. It is used up here.
        payload: The decoded token.
        user: The guest account.
        guest_session: Guest-hold session id of the confirming browser.

    Returns:
        The tickets, or the reservation of a cart that is paid online.

    Raises:
        HttpError: If the token was used, or a check of the cart fails.
        UserIsIneligibleError: If the eligibility checks fail.
        CheckboxRequiredError: A token from before the checkboxes, and a box is now required.
        GuestCartExpiredError: The link of a stored cart (#2118) is expired, what was stored is gone, or the
            reservation ended.
        GuestAccountExistsError: The guest of a stored cart has a full account now, which pays after a login.
    """
    if payload.cart_key is None:
        return _issue_tickets(token, payload, user, guest_session)

    if not user.guest:  # the public payment step takes only the reservations of guests
        raise GuestAccountExistsError()
    # Read the cart first: an earlier click deletes it after its commit, so then its reservation is visible.
    stored = guest_cart_store.load(payload.cart_key)
    if payload.exp <= timezone.now():
        # A click from just before the end can still be at work. Wait for its result, as below for two valid clicks.
        _lock_guest(user)
    if (earlier := _answer_of_earlier_click(payload)) is not None:
        return earlier
    if stored is None:
        raise GuestCartExpiredError()

    # VIES is a network call, so it comes before every row lock (#632).
    buyer_vat_context = stripe_service.resolve_attendee_vat_for_reserve(billing_info=stored.billing_info)
    # The account is the first lock of the global order, also of the link claim. The second of two clicks at once
    # waits here. It then gets the reservation of the first, and not a refusal that the first one caused.
    _lock_guest(user)
    if (earlier := _answer_of_earlier_click(payload)) is not None:
        return earlier

    try:
        response = _issue_tickets(
            token,
            stored.payload,
            user,
            guest_session,
            billing_info=stored.billing_info,
            buyer_vat_context=buyer_vat_context,
            reservation_id=guest_cart_store.reservation_id_for(payload),
        )
    except person_store.PersonsGoneError:
        raise GuestCartExpiredError() from None
    cart_key = payload.cart_key
    transaction.on_commit(lambda: guest_cart_store.discard(cart_key), robust=True)
    return response


def _issue_tickets(
    token: str,
    payload: schema.GuestTicketJWTPayloadSchema,
    user: RevelUser,
    guest_session: str | None,
    *,
    billing_info: schema.BuyerBillingInfoSchema | None = None,
    buyer_vat_context: "BuyerVATContext | None" = None,
    reservation_id: UUID | None = None,
) -> schema.BatchCheckoutResponse:
    """Check the cart again, create its tickets and use up the token.

    Args:
        token: The token of the emailed link.
        payload: The cart, from the token or from ``guest_cart_store``.
        user: The guest account.
        guest_session: Guest-hold session id of the confirming browser.
        billing_info: The billing data of a stored cart.
        buyer_vat_context: The result of VIES for ``billing_info``.
        reservation_id: The id for the reservation of an online cart. None: a random one.

    Returns and raises: see :func:`confirm_guest_tickets`.
    """
    event = get_object_or_404(models.Event, id=payload.event_id)

    # Normalize both token generations into one shape (#846): a v2 (grouped)
    # token carries `groups` directly; a v1 (flat) token — every one minted
    # before this deploy, plus one built by create_guest_ticket_token's
    # single-tier form — synthesizes a single group from its top-level fields,
    # preserving the legacy "no tickets list" fallback to the user's own name.
    if payload.groups:
        raw_groups = payload.groups
    else:
        if payload.tier_id is None:
            # Every legacy (v1) token was minted with a tier_id; a payload with
            # neither `groups` nor `tier_id` is not a shape this schema allows to
            # exist, but mypy can't see that across the discriminated union.
            raise HttpError(400, str(_("Invalid token payload.")))
        raw_groups = [
            schema.GuestCheckoutGroupPayload(
                tier_id=payload.tier_id,
                tickets=payload.tickets or [schema.GuestTicketItemPayload(guest_name=user.get_display_name())],
                pwyc_amount=payload.pwyc_amount,
                price_category_id=payload.price_category_id,
                accessible_required=payload.accessible_required,
            )
        ]

    tiers = {
        raw_group.tier_id: get_object_or_404(models.TicketTier, id=raw_group.tier_id, event=event)
        for raw_group in raw_groups
    }

    claim_carried_link(user, event, payload.event_token_id, tiers.keys())

    # Re-check eligibility (event state may have changed)
    manager = EventManager(user, event)
    manager.check_eligibility(raise_on_false=True)

    # Back to TicketPurchaseItem, once per group, for the discount re-check and the cart. Persons that are
    # gone (#2072) refuse here, before any ticket, place, payment or use of the token.
    items_by_tier = person_store.load(payload.persons_key, raw_groups)

    groups = [
        CartGroup(
            tier=tiers[raw_group.tier_id],
            items=items_by_tier[raw_group.tier_id],
            pwyc_amount=raw_group.pwyc_amount,
            price_category_id=raw_group.price_category_id,
            accessible_required=raw_group.accessible_required,
        )
        for raw_group in raw_groups
    ]

    # Re-validate the discount code if one was stored in the token, exactly like
    # the multi-tier checkout endpoint (#846): only the groups it actually
    # applies to get it, so a code scoped to one tier cannot leak a discount
    # onto the rest of a multi-tier cart.
    dc, valid_tier_ids = None, None
    if payload.discount_code:
        dc, valid_tier_ids = discount_code_service.validate_cart_discount(payload.discount_code, event, groups, user)

    # Use BatchTicketService for proper seat handling. Deliberately NOT ``unconfirmed_guest``: reaching
    # this point means the buyer clicked the emailed link, which IS the email confirmation (#1430).
    service = BatchTicketService(
        event,
        user=user,
        groups=groups,
        discount_code=dc,
        discount_valid_tier_ids=valid_tier_ids,
        # Prefer the hold-owner session captured in the token so the buyer's own
        # holds are consumed even when confirming from a different device; fall
        # back to the confirming request's cookie for legacy tokens (None).
        guest_session=payload.guest_session or guest_session,
        attribution=payload.attribution,
        # The answers of the request. None (an old token) checks the current boxes with no answers.
        confirmed_answers=guest_checkbox_service.confirmed_answers(payload, tiers, raw_groups),
        # As for an RSVP: a switch-off between the email and the click drops the note, never the purchase.
        note=payload.note if event.accept_rsvp_notes else "",
        guest_pronouns=payload.pronouns,
        reservation_id=reservation_id,
    )
    result = service.create_batch(billing_info=billing_info, buyer_vat_context=buyer_vat_context)

    # Burn the token only after a successful creation (a failed confirm above leaves it usable); the
    # loser of two concurrent clicks is refused here and the surrounding atomic rolls its tickets back.
    consume_one_shot_token(token)
    transaction.on_commit(lambda: person_store.discard(payload.persons_key), robust=True)

    # Branch on the returned SHAPE, as at the first call site (#740). create_batch reserves and returns
    # (tickets, reservation_id) for a stored online cart (#2118), and for a tier that was flipped to ONLINE
    # between the email being sent and the buyer clicking it. The buyer must get the reservation handle.
    if isinstance(result, tuple):
        return _reservation_response(result[1])

    if reservation_id is not None:  # a stored cart that ends at zero: no payment row links the tickets to the token
        guest_cart_store.remember_tickets(payload, [ticket.pk for ticket in result])
    return schema.BatchCheckoutResponse(
        checkout_url=None,
        tickets=[schema.UserTicketSchema.from_orm(t) for t in result if not t.is_group_companion],
    )
