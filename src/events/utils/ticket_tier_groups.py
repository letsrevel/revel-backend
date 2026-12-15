"""Write-time rules for group tickets (``TicketTier.people_per_ticket`` > 1, #1770).

A group tier sells one ticket for N people. Capacity counts places, not tickets.
This module is pure utility: it touches models only, never services, so it is safe to import from ``events.models``.
"""

import typing as t

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _

from events.utils.coverage_lock import lock_row

if t.TYPE_CHECKING:
    from events.models import Event, TicketTier

FIELD = "people_per_ticket"


def waitlist_group_message() -> str:
    """The one error text for the waitlist and group tier conflict (a group tier and a waitlist exclude each other)."""
    return str(_("Waitlists are not supported yet for events with group tickets."))


def validate_group_tier(tier: "TicketTier") -> None:
    """Refuse a group tier that conflicts with another rule, and a size change after the first sale.

    Args:
        tier: the tier being validated.

    Raises:
        DjangoValidationError: keyed on ``people_per_ticket`` (or ``total_quantity``).
    """
    from events.models import TicketTier

    size = tier.people_per_ticket
    stored_size = None if tier._state.adding else _stored(tier.pk, "people_per_ticket")
    if stored_size is not None and stored_size != size:
        # Lock only on a real size change: every tier save runs clean(), and an unconditional lock here would take
        # the tier row out of the global lock order on paths that hold later locks. Checkout re-checks the size
        # under the tier lock, so a sale and a size change cannot both pass.
        lock_row(TicketTier, tier.pk)
        if _stored(tier.pk, "quantity_sold"):
            raise DjangoValidationError({FIELD: _("The group size cannot change after the first sale.")})
    if size <= 1:
        return
    if tier.seat_assignment_mode != TicketTier.SeatAssignmentMode.NONE:
        raise DjangoValidationError({FIELD: _("Group tickets cannot use assigned seating.")})
    if tier.category_prices:
        raise DjangoValidationError({FIELD: _("Group tickets cannot use category prices.")})
    if tier.grants_membership_tier_id:
        raise DjangoValidationError({FIELD: _("Group tickets cannot grant a day membership.")})
    if not tier._state.adding and tier.series_pass_links.exists():
        raise DjangoValidationError({FIELD: _("A tier linked to a series pass cannot sell group tickets.")})
    if tier.total_quantity is not None and tier.total_quantity % size != 0:
        raise DjangoValidationError({"total_quantity": _("The total quantity must be a multiple of the group size.")})
    _validate_against_event(tier, size)


def _stored(pk: t.Any, field: str) -> t.Any:
    """The committed value of one tier column (None when the row is gone)."""
    from events.models import TicketTier

    return TicketTier.objects.filter(pk=pk).values_list(field, flat=True).first()


def _validate_against_event(tier: "TicketTier", size: int) -> None:
    """Check a group tier against the event's cap per user and its waitlist, under the event row lock."""
    from events.models import Event

    # Read the cap under the event row lock, from the committed row: the cached ``tier.event`` may be stale (E12).
    # Global lock order: TicketTier before Event before Venue. The tier services take this lock before any venue
    # lock (#1770), so here it is a no-op on a row the transaction already holds.
    lock_row(Event, tier.event_id)
    cap = Event.objects.filter(pk=tier.event_id).values_list("max_tickets_per_user", flat=True).first()
    if cap is not None and size > cap:
        raise DjangoValidationError({FIELD: _("The group size is above the event's limit of tickets per user.")})
    # The waitlist offers one place per freed place and cannot reserve a whole group (#1770). The event row is
    # already locked above, so this read is of the committed value.
    if Event.objects.filter(pk=tier.event_id, waitlist_open=True).exists():
        raise DjangoValidationError({FIELD: waitlist_group_message()})


def validate_event_cap_vs_group_tiers(event: "Event") -> None:
    """Refuse an event cap per user that is lower than the group size of one of its tiers.

    Args:
        event: the event being validated. A new event has no tiers, so it is skipped.

    Raises:
        DjangoValidationError: keyed on ``max_tickets_per_user``.
    """
    if event._state.adding or event.max_tickets_per_user is None:
        return
    if event.ticket_tiers.filter(people_per_ticket__gt=max(1, event.max_tickets_per_user)).exists():
        raise DjangoValidationError(
            {"max_tickets_per_user": _("The limit is lower than the group size of a ticket tier of this event.")}
        )


def validate_waitlist_vs_group_tiers(event: "Event") -> None:
    """Refuse an open waitlist on an event that has a group tier (#1770).

    Args:
        event: the event being validated. A new event has no tiers, so it is skipped.

    Raises:
        DjangoValidationError: keyed on ``waitlist_open``.
    """
    from events.models import Event

    if event._state.adding or not event.waitlist_open:
        return
    # Same lock as the tier side (``_validate_against_event``): the two checks then serialise on the Event row.
    lock_row(Event, event.pk)
    if event.ticket_tiers.filter(people_per_ticket__gt=1).exists():
        raise DjangoValidationError({"waitlist_open": waitlist_group_message()})
