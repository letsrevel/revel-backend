"""The rules of a checkout with tickets for other people (#2072).

``BatchTicketService.create_batch`` runs them on the locked tiers, before any price, discount, payment or write.
The rules for the persons themselves are in ``day_member_rules``.
"""

from uuid import UUID

from django.db.models import Count

from accounts.models import RevelUser
from events.day_member_errors import DayMemberNotAllowedError, DayMemberRequiredError
from events.models import Event, Ticket, TicketTier
from events.service import day_member_notice, day_member_rules
from events.service.batch_ticket_service.context import CartGroup


def has_person(groups: list[CartGroup]) -> bool:
    """Whether a ticket of the cart is for another person."""
    return any(item.day_member is not None for group in groups for item in group.items)


def assert_cart(
    buyer: RevelUser, event: Event, groups: list[CartGroup], *, count_held: bool, unconfirmed_guest: bool
) -> None:
    """Check the tickets for other people, and the buyer's own tickets on tiers that grant a membership.

    No query for a cart without persons on tiers that grant nothing.

    Args:
        buyer: The buyer.
        event: The event.
        groups: The cart's groups, bound to the locked tiers.
        count_held: Whether the buyer's stored tickets and declined addresses count. False for an anonymous
            caller, who must not learn them. The same value as for ``assert_per_user_limits``.
        unconfirmed_guest: The buyer did not prove their address: see ``day_member_rules.check_persons``.

    Raises:
        DayMemberNotAllowedError: A person on a tier that takes none.
        DayMemberRequiredError: More than one ticket of the buyer on a tier that grants a membership.
        DayMemberError: A person breaks a rule of ``day_member_rules.check_persons``.
        DayMemberLimitError: A 24 h limit is reached.
    """
    _assert_tiers_take_persons(groups)
    _assert_one_own_ticket(buyer, event, groups, count_held=count_held)
    persons = [
        day_member_rules.PersonPosition(
            group.tier.pk,
            index,
            day_member_rules.clean_person(item.day_member.full_name, item.day_member.email)[1],
        )
        for group in groups
        for index, item in enumerate(group.items)
        if item.day_member is not None
    ]
    day_member_rules.check_persons(buyer, event, persons, count_held=count_held, unconfirmed_guest=unconfirmed_guest)


def _assert_tiers_take_persons(groups: list[CartGroup]) -> None:
    """Refuse a person on a tier without a grant, a limit above 1 and a confirmed notice."""
    first: list[tuple[TicketTier, int]] = []  # each tier with a person, and the position of the first one
    for group in groups:
        index = next((i for i, item in enumerate(group.items) if item.day_member is not None), None)
        if index is not None:
            first.append((group.tier, index))
    if not first:
        return
    allowed = day_member_notice.day_member_tier_ids([tier for tier, _index in first])
    for tier, index in first:
        if tier.pk not in allowed:
            raise DayMemberNotAllowedError(tier_id=tier.pk, index=index)


def _assert_one_own_ticket(buyer: RevelUser, event: Event, groups: list[CartGroup], *, count_held: bool) -> None:
    """At most one ticket of each granting tier is the buyer's own. A group tier cannot grant (``TicketTier``)."""
    # A limit of 1 needs no check here: ``assert_per_user_limits`` already allows one ticket.
    granting = [g for g in groups if g.tier.grants_membership_tier_id and g.tier.max_tickets_per_user != 1]
    if not granting:
        return
    held: dict[UUID, int] = {}
    if count_held:
        # Not a series pass ticket, and not a ticket for another person (also after their data was deleted).
        rows = (
            Ticket.objects.filter(
                event=event,
                user=buyer,
                tier_id__in=[group.tier.pk for group in granting],
                held_pass__isnull=True,
                day_member__isnull=True,
            )
            .exclude(status=Ticket.TicketStatus.CANCELLED)
            .values("tier_id")
            .annotate(count=Count("id"))
        )
        held = {row["tier_id"]: row["count"] for row in rows}
    for group in granting:
        own = [index for index, item in enumerate(group.items) if item.day_member is None]
        room = 0 if held.get(group.tier.pk) else 1
        if len(own) > room:
            raise DayMemberRequiredError(tier_id=group.tier.pk, index=own[room])
