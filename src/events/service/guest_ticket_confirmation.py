"""The click on the emailed link of a guest cart: it creates the tickets, or reserves a cart that is paid online."""

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.jwt import consume_one_shot_token
from accounts.models import RevelUser
from events import models, schema
from events.service import day_member_guest_store as person_store
from events.service import discount_code_service, guest_checkbox_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.event_manager import EventManager
from events.service.guest_links import claim_carried_link


@transaction.atomic
def confirm_guest_tickets(
    token: str, payload: schema.GuestTicketJWTPayloadSchema, user: RevelUser, guest_session: str | None
) -> schema.BatchCheckoutResponse:
    """Create the tickets of a confirmed guest cart.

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
    )
    result = service.create_batch()

    # Burn the token only after a successful creation (a failed confirm above leaves it usable); the
    # loser of two concurrent clicks is refused here and the surrounding atomic rolls its tickets back.
    consume_one_shot_token(token)
    transaction.on_commit(lambda: person_store.discard(payload.persons_key), robust=True)

    # Branch on the returned SHAPE, as at the first call site (#740). The token
    # is only minted for non-online tiers, but the tier can be flipped to ONLINE
    # between the email being sent and the buyer clicking it — then create_batch
    # reserves and returns (tickets, reservation_id), and the buyer must get the
    # reservation handle rather than a 500 for work already committed.
    if isinstance(result, tuple):
        _tickets, reservation_id = result
        return schema.BatchCheckoutResponse(
            checkout_url=None,
            tickets=[],
            reservation_id=reservation_id,
            requires_payment=True,
        )

    return schema.BatchCheckoutResponse(
        checkout_url=None,
        tickets=[schema.UserTicketSchema.from_orm(t) for t in result if not t.is_group_companion],
    )
