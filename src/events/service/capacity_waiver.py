"""One ticket over a limit: who may buy it, and on which tiers.

An invitation with ``overrides_max_attendees`` lets its holder buy one ticket although the event maximum
(``Event.effective_capacity``) or the tier's ``total_quantity`` is reached. All of these must hold:

- the person holds no non-cancelled ticket for the event;
- the cart is exactly one ticket;
- the tier has no seat assignment and sells single tickets (``people_per_ticket == 1``);
- neither the event nor the tier has a limit of 0 tickets for each person.

An anonymous guest request proves no address. There the invitation counts only when the link of the request grants the
waiver (:func:`link_waives_capacity`). The click on the emailed link proves the address, so there it always counts.

The capacity of a sector always counts. Box office sales and series passes never get the extra ticket.

A pending waitlist offer also keeps one place: its holder can buy one ticket although the event maximum is reached.
It lifts nothing else: the tier quantity, the sector capacity and the limits for each person still count. Unlike the
invitation, it also works on a tier with seats, while a seat is free, and for a holder of a ticket.

The checkout, the eligibility gate, the user's event status and the public tier list all ask here.
"""

import typing as t
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, prefetch_related_objects
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventInvitation, EventToken, Ticket, TicketTier, VenueSeat, VenueSector, WaitlistOffer
from events.service import tier_eligibility
from events.service.seating.pick import load_taken_seats
from events.utils.tier_pricing import parse_price_map


def tier_takes_waiver(tier: TicketTier) -> bool:
    """Whether the extra ticket exists on this kind of tier: no seat, and one person per ticket."""
    return tier.seat_assignment_mode == TicketTier.SeatAssignmentMode.NONE and tier.people_per_ticket == 1


def has_capacity_waiver(event: Event, user: RevelUser) -> bool:
    """Whether the user's invitation to the event allows the extra ticket, read now and without a row lock."""
    return EventInvitation.objects.filter(event=event, user=user, overrides_max_attendees=True).exists()


def link_waives_capacity(event: Event, event_token: EventToken | None) -> bool:
    """Whether the invitation link of the request is for this event and allows the extra ticket."""
    return (
        event_token is not None
        and event_token.grants_invitation
        and event_token.event_id == event.pk
        and (event_token.invitation_payload or {}).get("overrides_max_attendees") is True
    )


def holds_ticket(event: Event, user: RevelUser) -> bool:
    """Whether the user holds a non-cancelled ticket for the event."""
    return Ticket.objects.filter(event=event, user=user).exclude(status=Ticket.TicketStatus.CANCELLED).exists()


def holds_waitlist_offer(event: Event, user: RevelUser) -> bool:
    """Whether the user has a pending, unexpired waitlist offer that keeps a place (not a cutoff one)."""
    return WaitlistOffer.objects.filter(
        event=event,
        user=user,
        status=WaitlistOffer.WaitlistOfferStatus.PENDING,
        expires_at__gt=timezone.now(),
        is_cutoff_batch=False,
    ).exists()


def _full_sector_ids(event: Event, tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The sectors of these tiers whose capacity is used up. At most two queries."""
    sector_ids = {tier.sector_id for tier in tiers if tier.sector_id}
    if not sector_ids:
        return set()
    capacities = dict(VenueSector.objects.filter(pk__in=sector_ids, capacity__gt=0).values_list("pk", "capacity"))
    taken = dict(
        Ticket.objects.filter(event=event, sector_id__in=capacities)
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .values_list("sector_id")
        .annotate(Count("id"))
    )
    return {pk for pk, capacity in capacities.items() if taken.get(pk, 0) >= t.cast(int, capacity)}


def _ids_with_room(event: Event, tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The tiers that take the extra ticket and whose sector is not full."""
    if event.max_tickets_per_user == 0:
        return set()
    covered = [tier for tier in tiers if tier_takes_waiver(tier) and tier.max_tickets_per_user != 0]
    full = _full_sector_ids(event, covered)
    return {tier.id for tier in covered if tier.sector_id not in full}


def _seated_ids_with_a_seat(event: Event, user: RevelUser, tiers: t.Collection[TicketTier]) -> set[UUID]:
    """The tiers with seats on which the checkout still finds one seat for the user. At most five queries.

    A seat that the user holds counts as free. A tier with zone prices sells only the seats of its zones and, when
    the buyer chooses the seat, the seats without a zone. An accessible seat counts, although a best-available buyer
    must ask for it.
    """
    if not tiers:
        return set()
    prefetch_related_objects(list(tiers), "sector")  # no query when the caller loaded the sectors
    zones_by_sector: dict[UUID, set[UUID | None]] = {}
    free_seats = VenueSeat.objects.filter(sector_id__in={tier.sector_id for tier in tiers}, is_active=True).exclude(
        pk__in=load_taken_seats(event, hold_owner_user=user).union()
    )
    for sector_id, zone_id in free_seats.order_by().values_list("sector_id", "default_price_category_id").distinct():
        zones_by_sector.setdefault(sector_id, set()).add(zone_id)

    found = set()
    for tier in tiers:
        best_available = tier.seat_assignment_mode == TicketTier.SeatAssignmentMode.BEST_AVAILABLE
        if tier.sector is None:
            continue
        if best_available and (tier.sector.venue_id != event.venue_id or tier.sector.kind != VenueSector.Kind.SEATED):
            continue  # best-available draws only from the seated sectors of the event's venue
        free_zones = zones_by_sector.get(tier.sector.pk, set())
        sold_zones: set[UUID | None] = set(parse_price_map(tier.category_prices))
        if sold_zones:
            free_zones = free_zones & (sold_zones if best_available else sold_zones | {None})
        if free_zones:
            found.add(tier.id)
    return found


def offer_tier_ids(event: Event, user: RevelUser, tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The tiers of a full event on which the user's waitlist offer buys one ticket. The caller checked the offer.

    The checkout only skips the event maximum, for a cart of one ticket. So the tier needs its own stock, one
    person per ticket, room within the user's limits and a free seat or, without seats, room in its sector.
    """
    single = [
        tier
        for tier in tiers
        if tier.people_per_ticket == 1 and (tier.total_available is None or tier.total_available > 0)
    ]
    if not single:
        return set()
    held: dict[UUID, int] = dict(
        Ticket.objects.filter(event=event, user=user)
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .values_list("tier_id")
        .annotate(Count("id"))
    )
    if event.max_tickets_per_user is not None and sum(held.values()) >= event.max_tickets_per_user:
        return set()
    within = [
        tier for tier in single if tier.max_tickets_per_user is None or held.get(tier.id, 0) < tier.max_tickets_per_user
    ]
    standing = [tier for tier in within if tier_takes_waiver(tier)]
    full = _full_sector_ids(event, standing)
    seated = [tier for tier in within if not tier_takes_waiver(tier)]
    return {tier.id for tier in standing if tier.sector_id not in full} | _seated_ids_with_a_seat(event, user, seated)


def waived_tier_ids(
    event: Event, user: RevelUser, tiers: t.Iterable[TicketTier] | None = None, *, count_held: bool = True
) -> set[UUID]:
    """The tiers on which the user can buy one ticket although the event or the tier is at its limit.

    Args:
        event: The event.
        user: The buyer.
        tiers: Tiers the user may buy from now. None reads them from ``tier_eligibility.get_eligible_tiers``.
        count_held: Whether a ticket the user holds takes the waiver away. False is for a guest, whose
            checkout counts the held tickets itself.

    Returns:
        The tier ids; empty without the invitation waiver.
    """
    if not has_capacity_waiver(event, user) or (count_held and holds_ticket(event, user)):
        return set()
    if tiers is None:
        tiers = tier_eligibility.get_eligible_tiers(event, user)
    return _ids_with_room(event, tiers)


def listing_waived_tier_ids(
    event: Event,
    user: RevelUser | AnonymousUser,
    tiers: t.Iterable[TicketTier],
    *,
    event_is_full: bool,
    event_token: EventToken | None,
) -> set[UUID]:
    """The sold out tiers of a public listing that this viewer can still buy one ticket of.

    A signed-in viewer gets it through an invitation or, on a full event, a waitlist offer.
    An anonymous viewer gets the waiver from an invitation link that grants it: guest checkout claims the link.

    Args:
        event: The event.
        user: The viewer, possibly anonymous.
        tiers: The listed tiers the viewer may buy from.
        event_is_full: Whether the event maximum is reached.
        event_token: The invitation link the request carries, if any.

    Returns:
        The tier ids. No query runs while neither the event nor a tier is at its limit.
    """
    at_limit = [
        tier for tier in tiers if event_is_full or (tier.total_available is not None and tier.total_available <= 0)
    ]
    if not at_limit:
        return set()
    if not user.is_anonymous:
        waived = waived_tier_ids(event, user, at_limit)
        if event_is_full and holds_waitlist_offer(event, user):
            waived |= offer_tier_ids(event, user, [tier for tier in at_limit if tier.id not in waived])
        return waived
    if not (event.can_attend_without_login and link_waives_capacity(event, event_token)):
        return set()
    return _ids_with_room(event, [tier for tier in at_limit if tier.can_purchase()])
