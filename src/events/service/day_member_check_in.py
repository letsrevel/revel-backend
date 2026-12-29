"""The door rules of a ticket that another person uses (#2072).

``check_in_service.check_in_ticket`` calls :func:`admit` under its locks, before anything is written.
"""

import dataclasses
from datetime import datetime
from uuid import UUID

from django.http import Http404

from events.day_member_errors import DayMemberConfirmPersonError, DayMemberMissingError, DayMemberNotInformedError
from events.models import (
    Event,
    MembershipRecord,
    MembershipRecordAcceptanceMethod,
    Organization,
    Ticket,
    TicketDayMember,
)
from events.models.ticket_day_member import DAY_MEMBER_QR_PREFIX
from events.schema.day_member import DoorDayMemberSchema, DoorDayMemberState
from events.service import (
    day_member_service,
    day_member_texts,
    day_member_view,
    day_membership_service,
)
from events.service.day_member_bans import is_person_banned, needs_name_check


def _waiting_view(row: TicketDayMember, organization: Organization) -> DoorDayMemberSchema:
    return DoorDayMemberSchema(
        state=DoorDayMemberState.WAITING,
        full_name=row.full_name,
        informed=row.emailed_at is not None,
        banned=is_person_banned(organization, row.email),
        name_check=needs_name_check(organization, row.full_name),
    )


def door_view(ticket: Ticket, organization: Organization) -> DoorDayMemberSchema | None:
    """The person of a ticket for door staff, before or after the check-in. None for the buyer's own ticket."""
    row = day_member_view.person_of(ticket)
    if row is None:
        return None
    state = day_member_view.door_state(row)
    if state == DoorDayMemberState.WAITING:
        return _waiting_view(row, organization)
    name = None
    if state == DoorDayMemberState.CONFIRMED:  # the register has the only copy
        name = MembershipRecord.objects.filter(ticket=ticket).values_list("full_name", flat=True).first()
    return DoorDayMemberSchema(state=state, full_name=name, informed=False, banned=False, name_check=False)


@dataclasses.dataclass(frozen=True, slots=True)
class Admission:
    """What the check-in answer says about the person, in place of the buyer."""

    membership: day_membership_service.MembershipSummary | None
    person: DoorDayMemberSchema


def admit(
    ticket: Ticket,
    event: Event,
    checked_in_at: datetime,
    *,
    code: str | None,
    confirm_person: bool,
    without_membership: bool,
    show_person: bool,
) -> Admission | None:
    """Apply the door rules to a ticket for another person, then write what the check-in does for them.

    A refusal writes nothing. Else the register entry is written (or not), and the row is blanked. Call it in
    the check-in transaction, after the ticket lock and before any write: the ticket save takes the ticket
    number sequence, which comes after the register in the lock order.

    Args:
        ticket: The locked ticket.
        event: The event.
        checked_in_at: The check-in time.
        code: The scanned string. None when the check-in did not come from a scan.
        confirm_person: Staff checked that this person is there.
        without_membership: Staff let the person in without a membership.
        show_person: False for OAuth app tokens: a refusal then carries no name and no texts.

    Returns:
        None for the buyer's own ticket, else what the answer shows.

    Raises:
        Http404: The scanned code is not the person's code any more.
        DayMemberMissingError: The ticket has no person.
        DayMemberNotInformedError: The email with the texts was not sent.
        DayMemberConfirmPersonError: Staff must confirm who is there.
    """
    if day_member_view.person_of(ticket) is None:
        return None
    row = TicketDayMember.objects.select_for_update().get(ticket_id=ticket.pk)
    ticket.day_member = row
    own_code = _is_own_code(row, code)
    state = day_member_view.door_state(row)
    if state == DoorDayMemberState.MISSING and not without_membership:
        raise DayMemberMissingError()
    if state != DoorDayMemberState.WAITING:  # deleted before: the person comes in, nothing is written
        return Admission(None, DoorDayMemberSchema(state=state, informed=False, banned=False, name_check=False))
    if not without_membership:
        if row.emailed_at is None:
            raise DayMemberNotInformedError()
        if not own_code and not confirm_person:
            raise DayMemberConfirmPersonError(
                full_name=row.full_name if show_person else "",
                organization_name=event.organization.name if show_person else "",
                texts=day_member_texts.shown(row) if show_person else [],
                banned=show_person and is_person_banned(event.organization, row.email),
            )
    view = _waiting_view(row, event.organization)
    record = None
    if not without_membership and not view.banned:
        method = (
            MembershipRecordAcceptanceMethod.CHECK_IN if own_code else MembershipRecordAcceptanceMethod.CHECK_IN_STAFF
        )
        record = day_membership_service.grant_for_person(ticket, row, event, checked_in_at, method)
    if record is None:
        day_member_service.erase(row, TicketDayMember.ErasedReason.ADMITTED_WITHOUT)
        return Admission(None, view.model_copy(update={"state": DoorDayMemberState.MISSING}))
    day_member_service.confirm(row)
    view = view.model_copy(update={"state": DoorDayMemberState.CONFIRMED, "full_name": record.full_name})
    return Admission(day_membership_service.summary_of_day_record(record), view)


def _is_own_code(row: TicketDayMember, code: str | None) -> bool:
    """Whether the person showed their own code. Decided on the locked row.

    A change of person or a deletion between the resolve and the lock ends the old code: 404.
    """
    if code is None or not code.startswith(DAY_MEMBER_QR_PREFIX):
        return False
    if row.code != UUID(code.removeprefix(DAY_MEMBER_QR_PREFIX)):
        raise Http404("Invalid ticket code.")
    return True
