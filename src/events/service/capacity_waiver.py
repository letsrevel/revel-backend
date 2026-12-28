"""One ticket over a limit: who may buy it, and on which tiers.

An invitation with ``overrides_max_attendees`` lets its holder buy one ticket although the event maximum
(``Event.effective_capacity``) or the tier's ``total_quantity`` is reached. All of these must hold:

- the person holds no non-cancelled ticket for the event;
- the cart is exactly one ticket;
- the tier has no seat assignment and sells single tickets (``people_per_ticket == 1``);
- neither the event nor the tier has a limit of 0 tickets for each person.

The capacity of a sector always counts. Box office sales and series passes never get the extra ticket.

A pending waitlist offer also keeps one place: its holder can buy one ticket although the event maximum is reached.
It lifts nothing else: the tier quantity, the sector capacity and the limits for each person still count. Unlike the
invitation, it also works on a tier with seats, and for a holder of a ticket.

The checkout, the eligibility gate, the user's event status and the public tier list all ask here.
"""

import typing as t
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.db.models import Count
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventInvitation, EventToken, Ticket, TicketTier, VenueSector, WaitlistOffer
from events.service import tier_eligibility


def tier_takes_waiver(tier: TicketTier) -> bool:
    """Whether the extra ticket exists on this kind of tier: no seat, and one person per ticket."""
    return tier.seat_assignment_mode == TicketTier.SeatAssignmentMode.NONE and tier.people_per_ticket == 1


def has_capacity_waiver(event: Event, user: RevelUser) -> bool:
    """Whether the user's invitation to the event allows the extra ticket, read now and without a row lock."""
    return EventInvitation.objects.filter(event=event, user=user, overrides_max_attendees=True).exists()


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


def _offer_tier_ids(event: Event, user: RevelUser, tiers: t.Iterable[TicketTier]) -> set[UUID]:
    """The tiers of a full event on which the user's waitlist offer still buys one ticket.

    The checkout only skips the event maximum, for a cart of one ticket. So the tier needs its own stock, one
    person per ticket, room within the user's limits and, without seats, room in its sector.
    """
    single = [
        tier
        for tier in tiers
        if tier.people_per_ticket == 1 and (tier.total_available is None or tier.total_available > 0)
    ]
    if not single or not holds_waitlist_offer(event, user):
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
    full = _full_sector_ids(event, [tier for tier in within if tier_takes_waiver(tier)])
    return {tier.id for tier in within if not tier_takes_waiver(tier) or tier.sector_id not in full}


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
        if event_is_full:
            waived |= _offer_tier_ids(event, user, [tier for tier in at_limit if tier.id not in waived])
        return waived
    link_waives = (
        event.can_attend_without_login
        and event_token is not None
        and event_token.grants_invitation
        and event_token.event_id == event.id
        and (event_token.invitation_payload or {}).get("overrides_max_attendees") is True
    )
    if not link_waives:
        return set()
    return _ids_with_room(event, [tier for tier in at_limit if tier.can_purchase()])
