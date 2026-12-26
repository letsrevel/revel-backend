"""Box-office door sales, comps, and reseat (spec §2, Phase 4).

Both writers lock the affected ``VenueSeat`` rows PK-ordered under
``select_for_update`` and re-check tickets + overrides + live holds before
writing. ``sell()`` additionally takes the coarse rows first (tier → event)
because it increments ``quantity_sold`` against tier/event capacity; ``reseat()``
changes no aggregate — it only rewrites the ticket's seat/sector, so locking the
two seat rows is sufficient.
"""

import uuid
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from events.models import Event, EventSeatOverride, Organization, Ticket, TicketSaleSource, TicketTier, VenueSeat
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService
from events.service.batch_ticket_service.eligibility import assert_event_sells_tickets
from events.service.guest import get_or_create_guest_user
from events.service.holder_visibility import is_known_holder, require_known_holder
from events.service.seating import holds as holds_service
from events.service.seating.pricing import TicketPrice, build_batch_pricing, should_stamp_price_paid
from events.service.ways_in import assert_staff_can_issue
from webhooks.service import org_events

_GUEST_NAME_MAX = 255  # TicketPurchaseItem.guest_name


def resolve_recipient(
    organization: Organization,
    email: str | None,
    user_id: uuid.UUID | None,
    first_name: str = "",
    last_name: str = "",
) -> RevelUser:
    """Resolve the ticket recipient for a box-office sale.

    ``user_id`` wins when given, and only for an account the organization knows through that
    account's own acts (see ``holder_visibility``; box-office tickets and staff RSVPs do not
    count). An email matching a registered account with a *verified* address reuses it — a
    staff-driven door sale attaching
    a ticket to that person's account is exactly right. Everything else goes through the guest
    helper: an existing guest is reused, an unknown email gets a new guest, and an unverified
    registered address is refused (it may not belong to whoever registered it).

    Args:
        organization: The selling organization.
        email: Recipient email (guest checkout style).
        user_id: Existing RevelUser id.
        first_name: Used only when a new guest user is created.
        last_name: Used only when a new guest user is created.

    Returns:
        The RevelUser the ticket will belong to.

    Raises:
        InvitationRequiredError: ``user_id`` names an account with no standing (400 ``invitation_required``).
        GuestAccountExistsError: the email belongs to an unverified registered account (400).
    """
    if user_id is not None:
        user = get_object_or_404(RevelUser, pk=user_id, is_active=True)
        require_known_holder(organization, user)
        return user
    assert email is not None  # schema enforces exactly one of email/user_id
    verified = RevelUser.objects.filter(email__iexact=email, guest=False, email_verified=True, is_active=True).first()
    if verified is not None:
        return verified
    return get_or_create_guest_user(email, first_name, last_name)


def _lock_seat_for_sale(event: Event, seat_id: uuid.UUID, recipient: RevelUser) -> VenueSeat:
    """Lock the seat row and re-verify it is sellable; release a box-office HELD override.

    Raises:
        HttpError: 400 for unknown/inactive/wrong-venue/killed seats,
            409 for occupied or foreign-held seats.
    """
    seat = VenueSeat.objects.select_for_update().filter(pk=seat_id).first()
    if seat is None or not seat.is_active or event.venue_id is None or seat.sector.venue_id != event.venue_id:
        raise HttpError(400, str(_("This seat is not available for this event.")))

    # Non-cancelled = occupied, matching the unique_ticket_event_seat constraint.
    if Ticket.objects.filter(event=event, seat=seat).exclude(status=Ticket.TicketStatus.CANCELLED).exists():
        raise HttpError(409, str(_("This seat already has a ticket.")))

    override = EventSeatOverride.objects.filter(event=event, seat=seat).first()
    if override is not None:
        if override.status == EventSeatOverride.OverrideStatus.KILLED:
            raise HttpError(400, str(_("This seat is blocked for this event.")))
        # HELD → sold is what box-office holds are for: release it as part of the sale.
        override.delete()

    try:
        holds_service.verify_and_consume_holds(event, [seat.id], user=recipient, guest_session=None)
    except holds_service.SeatHoldConflictError:
        raise HttpError(409, str(_("This seat is currently held by another buyer."))) from None
    return seat


@transaction.atomic
def sell(
    event: Event,
    tier: TicketTier,
    *,
    seat_id: uuid.UUID,
    payment_method: TicketTier.PaymentMethod,
    recipient: RevelUser,
    guest_name: str | None = None,
    first_name: str = "",
    last_name: str = "",
) -> Ticket:
    """Issue an ACTIVE ticket directly on a seat (door sale or comp).

    Reuses the purchase path's invariants via ``BatchTicketService``: tier/event
    capacity gates, denormalized venue/sector/seat, ``quantity_sold`` accounting,
    and bulk-create side effects.

    Pricing (spec §5.8):

    - **FREE** records ``price_paid=0.00``. A comp must never report tier-price
      revenue, whatever the seat is worth.
    - **AT_THE_DOOR on a category-priced tier** stamps the seat's *resolved*
      category price. This is a deliberate semantic shift: a null ``price_paid``
      means "report at the tier's **current** list price", so the sale used to
      track later repricing; stamping records purchase-time truth instead. The
      door-staff UI must display the amount to collect, or the cash in the drawer
      diverges from the recorded number.
    - **AT_THE_DOOR on a flat tier** still leaves ``price_paid`` null — one price
      exists, ``tier.price`` reconstructs it, and keeping the null confines the
      shift above to the tiers that actually need it.

    Args:
        event: The event being sold.
        tier: Tier chosen for price/reporting (must belong to the event — enforced
            by the controller lookup).
        seat_id: The seat to sell.
        payment_method: AT_THE_DOOR or FREE (schema-enforced).
        recipient: The user the ticket belongs to.
        guest_name: Ticket-holder name; defaults to the staff-typed first/last name, else the account's
            display name for a holder known to the organization, else the email staff supplied.
        first_name: Staff-typed first name, used only for the ``guest_name`` default.
        last_name: Staff-typed last name, used only for the ``guest_name`` default.

    Returns:
        The created ACTIVE ticket.

    Raises:
        HttpError: 400 if the event is RSVP-only, cancelled or finished, or the tier sells group tickets; on
            capacity (429/400), seat conflicts (400/409), or a door sale of a seat whose category the tier
            does not price (400).
    """
    assert_event_sells_tickets(event)
    service = BatchTicketService(event, tier, recipient)
    # The recipient's account row first, as in create_batch (#1476).
    lock_account_for_checkout(recipient)
    # Coarse locks first (tier → event), matching create_batch's order.
    locked_tier = get_object_or_404(TicketTier.objects.select_for_update(), pk=tier.pk)
    # Read under the lock: a size change commits only with no sale, and the passed instance may be stale.
    if locked_tier.people_per_ticket > 1:
        raise HttpError(400, str(_("Group tickets cannot be sold at the box office.")))
    # Always, also without a capacity: a cancel waits for this lock. NO KEY, because a seat override that waits
    # for our seat takes KEY SHARE on the event at its commit.
    locked_event = get_object_or_404(Event.objects.select_for_update(no_key=True), pk=event.pk)
    assert_staff_can_issue(locked_event)
    service.assert_tier_capacity(locked_tier, 1)
    service.assert_event_capacity(1)

    seat = _lock_seat_for_sale(locked_event, seat_id, recipient)

    if not guest_name:
        typed = f"{first_name} {last_name}".strip()
        # A known holder keeps their own name; anyone else gets only what staff supplied (ADR-0020).
        own = recipient.get_display_name() if is_known_holder(event.organization, recipient) else recipient.email
        guest_name = (typed or own)[:_GUEST_NAME_MAX]
    item = TicketPurchaseItem(guest_name=guest_name)
    is_comp = payment_method == TicketTier.PaymentMethod.FREE
    if is_comp:
        # A comp must not report tier-price revenue.
        lines = [TicketPrice(unit_price=Decimal("0.00"), discount_amount=Decimal("0.00"))]
    else:
        # AT_THE_DOOR: the seat's resolved price. An unpriced painted category is refused by
        # build_batch_pricing itself (spec §4.3) — a door sale at the wrong price is exactly as
        # bad as a web sale at the wrong price. Deliberately no staff override: an override
        # selling at tier.price is indistinguishable in the books from the bug. The escape
        # hatches are a comp (honestly 0.00, the branch above) or pricing the category, which
        # takes seconds and fixes every future sale.
        lines = build_batch_pricing(locked_tier, [seat]).lines
    # One authority for the stamp, shared with checkout (spec §5.5): a comp always records its
    # 0.00, a category-priced door sale records the seat's price (semantic shift — null tracked
    # *later* repricing, stamping is purchase-time truth), a flat-tier door sale stays null so
    # fixed-price reporting keeps falling back to tier.price.
    stamp_price_paid = should_stamp_price_paid(locked_tier, is_comp=is_comp)
    tickets = service.create_tickets(
        [item],
        [seat],
        Ticket.TicketStatus.ACTIVE,
        lines,
        tier=locked_tier,
        discount_code=None,
        stamp_price_paid=stamp_price_paid,
        sale_source=TicketSaleSource.BOX_OFFICE_COMP if is_comp else TicketSaleSource.BOX_OFFICE_SALE,
    )
    TicketTier.objects.filter(pk=locked_tier.pk).update(quantity_sold=F("quantity_sold") + 1)
    service.trigger_bulk_create_side_effects(tickets)
    # Door sales bypass create_batch (no cart to hoist into), so claim the offer here —
    # mirrors the cart-level call create_batch makes after every group is written.
    service.claim_waitlist_offer_if_any()
    org_events.emit_tickets_sold(tickets, "comp" if is_comp else "box_office")
    return tickets[0]


@transaction.atomic
def reseat(event: Event, *, ticket_id: uuid.UUID, target_seat_id: uuid.UUID) -> Ticket:
    """Move a PENDING/ACTIVE ticket to another free seat in the same price category.

    v1 restricts reseat to seats whose ``default_price_category`` equals the
    current seat's (cross-category reseat has an unresolved money question —
    spec §8). Both seat rows are locked PK-ordered before re-checking.

    **That constraint is load-bearing since category pricing (spec §5.8).** It
    used to be cosmetic; now it is the only thing keeping the ticket's already
    stamped ``price_paid`` truthful after a move — moving a €30 Standard ticket
    onto an €80 Premium seat would leave the buyer sitting in Premium having paid
    Standard, with the books saying Standard. Do not relax it without deciding
    what happens to the money (pinned by ``test_reseat_cross_category_rejected``
    and ``test_reseat_same_category_preserves_price_paid``).

    Args:
        event: The event the ticket belongs to.
        ticket_id: The ticket to move.
        target_seat_id: The seat to move it onto.

    Returns:
        The updated ticket.

    Raises:
        HttpError: 400 for invalid ticket state/target, 409 for occupied or
            foreign-held targets.
    """
    ticket = get_object_or_404(Ticket.objects.select_related("seat__sector", "user"), pk=ticket_id, event=event)
    if ticket.status not in (Ticket.TicketStatus.PENDING, Ticket.TicketStatus.ACTIVE):
        raise HttpError(400, str(_("Only pending or active tickets can be reseated.")))
    current = ticket.seat
    if current is None:
        raise HttpError(400, str(_("This ticket has no seat assigned.")))
    if target_seat_id == current.id:
        raise HttpError(400, str(_("The ticket is already on this seat.")))

    locked = {
        s.pk: s
        for s in VenueSeat.objects.filter(pk__in=[current.pk, target_seat_id]).order_by("pk").select_for_update()
    }
    target = locked.get(target_seat_id)
    if target is None or not target.is_active or target.sector.venue_id != current.sector.venue_id:
        raise HttpError(400, str(_("The target seat is not available for this event.")))
    if target.default_price_category_id != current.default_price_category_id:
        raise HttpError(400, str(_("Reseat is limited to seats in the same price category.")))
    if Ticket.objects.filter(event=event, seat=target).exclude(status=Ticket.TicketStatus.CANCELLED).exists():
        raise HttpError(409, str(_("The target seat already has a ticket.")))
    if EventSeatOverride.objects.filter(event=event, seat=target).exists():
        raise HttpError(400, str(_("The target seat is blocked for this event.")))
    try:
        holds_service.verify_and_consume_holds(event, [target.id], user=ticket.user, guest_session=None)
    except holds_service.SeatHoldConflictError:
        raise HttpError(409, str(_("The target seat is currently held by another buyer."))) from None

    ticket.seat = target
    ticket.sector_id = target.sector_id
    ticket.save(update_fields=["seat", "sector"])
    return ticket
