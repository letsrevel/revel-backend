"""The persons of a guest cart that waits for its emailed confirmation link (#2072).

The link carries the cart in its URL, so the names and addresses of other people stay out of it: they wait in
the cache under a random key, only as long as the token lives. The token has the key and, for each tier, the
positions of the tickets that have a person.
"""

import secrets
import typing as t
from datetime import timedelta
from uuid import UUID

from django.core.cache import cache
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from events import schema
from events.schema.day_member import DayMemberInput

if t.TYPE_CHECKING:
    from events.service.batch_ticket_service.context import CartGroup

# The lifetime of the confirmation token of a guest RSVP or cart, and of what waits with it. The emails say it in hours.
GUEST_TOKEN_LIFETIME = timedelta(hours=1)


class PersonsGoneError(HttpError):
    """The persons of a cart are gone, or do not fit the cart."""


def _cache_key(key: str) -> str:
    return f"day-member-guest-cart:{key}"


def positions(group: "CartGroup") -> list[int]:
    """The positions of the tickets of a group that have a person."""
    return [index for index, item in enumerate(group.items) if item.day_member is not None]


def store(groups: "list[CartGroup]") -> str | None:
    """Keep the persons of a cart until its confirmation.

    Args:
        groups: The validated cart.

    Returns:
        The random key of the entry, or None when the cart has no person.
    """
    persons = {
        (group.tier.id, index): (item.day_member.full_name, item.day_member.email)
        for group in groups
        for index, item in enumerate(group.items)
        if item.day_member is not None
    }
    if not persons:
        return None
    key = secrets.token_urlsafe(24)
    cache.set(_cache_key(key), persons, timeout=int(GUEST_TOKEN_LIFETIME.total_seconds()))
    return key


def load(
    key: str | None, groups: "list[schema.GuestCheckoutGroupPayload]"
) -> "dict[UUID, list[schema.TicketPurchaseItem]]":
    """The items of each tier of a token, with their persons.

    Args:
        key: The key in the token; None for a cart without persons.
        groups: The groups of the token.

    Returns:
        The purchase items by tier, in the order of the token.

    Raises:
        PersonsGoneError: 400 when the persons are gone or do not fit the cart. A ticket of another person must
            never become a ticket of the buyer.
    """
    marked = {(group.tier_id, index) for group in groups for index in group.persons}
    persons: dict[tuple[UUID, int], tuple[str, str]] = (cache.get(_cache_key(key)) if key else None) or {}
    if persons.keys() != marked:
        message = _("The details of the other people are no longer available. Please start the purchase again.")
        raise PersonsGoneError(400, str(message))
    items: dict[UUID, list[schema.TicketPurchaseItem]] = {}
    for group in groups:
        items[group.tier_id] = []
        for index, item in enumerate(group.tickets):
            person = persons.get((group.tier_id, index))
            items[group.tier_id].append(
                schema.TicketPurchaseItem(
                    guest_name=item.guest_name or None,
                    seat_id=item.seat_id,
                    day_member=DayMemberInput(full_name=person[0], email=person[1]) if person else None,
                )
            )
    return items


def discard(key: str | None) -> None:
    """Delete the persons of a cart that was confirmed."""
    if key:
        cache.delete(_cache_key(key))
