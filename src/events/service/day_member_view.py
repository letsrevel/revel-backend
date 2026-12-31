"""What the buyer and staff see of the person of a ticket (#2072). Pure reads of the loaded row, no query.

Load the row with ``select_related("day_member")`` (``Ticket.objects.full()`` does), else each ticket costs a query.
"""

import typing as t

from events.models import Ticket, TicketDayMember
from events.schema.day_member import (
    BuyerDayMemberSchema,
    BuyerDayMemberState,
    DayMemberEmailStatus,
    DoorDayMemberState,
    TicketDayMemberSummarySchema,
)

_State = TicketDayMember.State


def person_of(ticket: Ticket) -> TicketDayMember | None:
    """The person row of a ticket; None for the buyer's own ticket."""
    return t.cast(TicketDayMember | None, getattr(ticket, "day_member", None))


def _buyer_state(ticket: Ticket, row: TicketDayMember) -> BuyerDayMemberState:
    if ticket.status == Ticket.TicketStatus.CANCELLED:
        return BuyerDayMemberState.CANCELLED
    if ticket.status == Ticket.TicketStatus.CHECKED_IN or row.state == _State.CONFIRMED:
        return BuyerDayMemberState.CHECKED_IN
    if row.state == _State.CANCELLED or row.erased_reason == TicketDayMember.ErasedReason.CANCELLED:
        return BuyerDayMemberState.CANCELLED  # the event is cancelled, the ticket keeps its status
    return BuyerDayMemberState.WAITING if row.state == _State.WAITING else BuyerDayMemberState.DELETED


def _email_status(row: TicketDayMember) -> DayMemberEmailStatus | None:
    if row.state != _State.WAITING:
        return None
    if row.emailed_at is not None:
        return DayMemberEmailStatus.SENT
    return DayMemberEmailStatus.NOT_SENT if row.email_failed_at is not None else DayMemberEmailStatus.QUEUED


def for_buyer(ticket: Ticket) -> BuyerDayMemberSchema | None:
    """The person as the buyer sees them: what they typed and the state, nothing about an account or a ban."""
    row = person_of(ticket)
    if row is None:
        return None
    state = _buyer_state(ticket, row)
    hidden = row.state == _State.CANCELLED  # kept for the cancellation email only
    return BuyerDayMemberSchema(
        state=state,
        full_name=None if hidden else row.full_name or None,
        email=None if hidden else row.email or None,
        email_status=_email_status(row),
    )


def door_state(row: TicketDayMember) -> DoorDayMemberState:
    """The state for staff."""
    if row.state == _State.WAITING:
        return DoorDayMemberState.WAITING
    if row.state == _State.CONFIRMED:
        return DoorDayMemberState.CONFIRMED
    if row.erased_reason == TicketDayMember.ErasedReason.EVENT_OVER:
        return DoorDayMemberState.EXPIRED
    return DoorDayMemberState.MISSING


def for_staff_list(ticket: Ticket) -> TicketDayMemberSummarySchema | None:
    """The person in a row of the staff ticket list."""
    row = person_of(ticket)
    if row is None:
        return None
    name = None if row.state == _State.CANCELLED else row.full_name or None
    return TicketDayMemberSummarySchema(state=door_state(row), full_name=name)
