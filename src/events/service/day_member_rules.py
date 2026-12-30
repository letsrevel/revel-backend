"""The checkout rules for the persons of tickets for other people (#2072).

A person who could not buy their own ticket is refused (``day_member_bans``). The answer does not say why, and no
other rule looks up an account of the person's address.
"""

import dataclasses
from collections.abc import Sequence
from uuid import UUID

from django.utils.translation import gettext_lazy as _

from accounts.models import RevelUser
from accounts.utils.email_normalization import normalize_email_for_matching
from events.day_member_errors import (
    DayMemberDeclinedError,
    DayMemberDuplicateError,
    DayMemberIsBuyerError,
    DayMemberLimitError,
    DayMemberNotAllowedError,
    DayMemberRefusedError,
)
from events.models import Event, Ticket, TicketDayMember
from events.service import day_member_bans, day_member_service
from events.utils.day_member_names import clean_person_name


@dataclasses.dataclass(frozen=True, slots=True)
class PersonPosition:
    """One person of a purchase, and their position in the cart."""

    tier_id: UUID
    index: int
    email: str
    full_name: str


def clean_person(full_name: str, email: str) -> tuple[str, str]:
    """Normalize the name and the address of a person.

    The whole address is lowercased, as the guest checkout does.

    Args:
        full_name: The name as typed.
        email: The address, already validated by the schema.

    Returns:
        The cleaned name and address.

    Raises:
        ValueError: The text is not a name.
    """
    return clean_person_name(full_name), email.strip().lower()


def _mailbox(email: str) -> str:
    """Two addresses with the same key reach the same mailbox."""
    return normalize_email_for_matching(email.strip().casefold())


def check_persons(
    buyer: RevelUser,
    event: Event,
    persons: Sequence[PersonPosition],
    *,
    count_held: bool = True,
    unconfirmed_guest: bool = False,
) -> None:
    """Check the persons that one buyer enters for one event. Reads only, but for the count of refusals.

    Args:
        buyer: The buyer.
        event: The event.
        persons: The persons, in the order of the cart.
        count_held: False checks the persons on their own, without the buyer's stored tickets and declined
            addresses. For an anonymous caller, who must not learn them.
        unconfirmed_guest: The buyer did not prove their address. A held address passes (the register takes one
            entry per person), a declined one gets the neutral limit answer, and refusals count for the client
            address too.

    Raises:
        DayMemberNotAllowedError: The buyer has an account with an unverified email.
        DayMemberIsBuyerError: The buyer's own address.
        DayMemberDuplicateError: An address is used twice, or is on another ticket of the buyer for the event.
        DayMemberDeclinedError: The address deleted its data.
        DayMemberLimitError: A 24 h limit is reached.
        DayMemberRefusedError: A person could not buy their own ticket.
    """
    if not persons:
        return
    if not buyer.guest and not buyer.email_verified:
        raise DayMemberNotAllowedError(
            str(_("Verify your email address before you buy a ticket for another person.")),
            tier_id=persons[0].tier_id,
            index=persons[0].index,
        )
    taken: set[str] = set()
    if count_held and not unconfirmed_guest:
        others = TicketDayMember.objects.filter(ticket__user_id=buyer.pk, ticket__event_id=event.pk).exclude(
            ticket__status=Ticket.TicketStatus.CANCELLED
        )
        taken = {_mailbox(email) for email in others.values_list("email", flat=True) if email}
    own = _mailbox(buyer.email)
    for person in persons:
        mailbox = _mailbox(person.email)
        if mailbox == own:
            raise DayMemberIsBuyerError(tier_id=person.tier_id, index=person.index)
        if mailbox in taken:
            raise DayMemberDuplicateError(tier_id=person.tier_id, index=person.index)
        if count_held and day_member_service.is_declined(buyer.pk, event.pk, person.email):
            if unconfirmed_guest:
                raise DayMemberLimitError()
            raise DayMemberDeclinedError(tier_id=person.tier_id, index=person.index)
        taken.add(mailbox)
    day_member_service.assert_within_limits(buyer.pk, [person.email for person in persons])
    refused = day_member_bans.first_refused_within_limit(
        buyer,
        event.organization,
        [(person.full_name, person.email) for person in persons],
        anonymous=unconfirmed_guest,
    )
    if refused is not None:
        raise DayMemberRefusedError(tier_id=persons[refused].tier_id, index=persons[refused].index)
