"""Which ticket of a guest cart gets the pronouns that the guest typed (#2117)."""

import typing as t

from accounts.utils.profile import normalized_name
from events.schema import GuestPronouns

if t.TYPE_CHECKING:
    from events.service.batch_ticket_service.context import CartGroup


def for_own_ticket(groups: "list[CartGroup]", pronouns: str, typed_name: str) -> GuestPronouns | None:
    """Pair the pronouns with the guest's own ticket.

    No row marks the ticket of the buyer. It is the first one in the cart that has no other person (#2072), is not
    a companion in a group ticket (#1770), and has no name or the name that the guest typed as their own. When in
    doubt, a name is another person's: the pronouns are never put on a ticket of somebody else.

    Args:
        groups: The cart.
        pronouns: The typed pronouns, possibly empty.
        typed_name: The guest's own name, as typed in the same request.

    Returns:
        The pronouns with the position of the ticket. None without pronouns, or when no ticket is the guest's own.
    """
    if not pronouns:
        return None
    own_names = {"", normalized_name(typed_name)}
    for group in groups:
        for index, item in enumerate(group.items):
            is_lead = index % group.tier.people_per_ticket == 0
            if is_lead and item.day_member is None and normalized_name(item.guest_name or "") in own_names:
                return GuestPronouns(pronouns, group.tier.pk, index)
    return None
