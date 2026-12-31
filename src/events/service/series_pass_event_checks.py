"""Per-event checks for the series pass flows: eligibility, event capacity and blacklist.

A series pass issues one ticket per covered event, so it must honour the rules a normal
ticket purchase applies to each of those events:

- ``BlacklistGate`` (hard and fuzzy name match), ``EventStatusGate`` and ``FullProfileGate``
  are reused as-is via ``EligibilityService.check_gates``. The remaining gates are covered
  elsewhere: ``QuestionnaireGate`` by ``series_pass_questionnaires``; ``MembershipGate`` /
  ``InvitationGate`` by the pass's own ``purchasable_by`` rule (coverage requires PUBLIC
  events); ``TicketSalesGate`` and ``AvailabilityGate`` by the pass-level quote and the
  tier/event capacity assertions.
- Event capacity uses the counting rules of ``BatchTicketService.assert_event_capacity``
  (``event_seats_available``), except that the buyer's own pending waitlist offer counts like
  anyone else's (the pass flows never claim it).
- The backfill and extension also apply the ``MEMBERS`` rule of the pass when they issue a ticket: the
  holder who bought it as a member must be an ACTIVE member at that moment (``lacks_required_membership``).
- Owners and staff are exempt from the blacklist and membership checks in the backfill and extension too.

Lock order for every writer that uses these helpers: pass row, then tiers pk-ordered, then
events pk-ordered. This is the batch checkout's own order (tier -> event).
"""

import typing as t
from datetime import datetime
from uuid import UUID

from django.http import Http404

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, MembershipRecord, TicketTier
from events.service.batch_ticket_service.capacity import event_seats_available
from events.service.event_manager import EventUserEligibility, UserIsIneligibleError
from events.service.event_manager.gates import BlacklistGate, EventStatusGate, FullProfileGate
from events.service.event_manager.service import EligibilityService
from events.utils.membership_access import is_eligible_member

_PURCHASE_GATES = (BlacklistGate, EventStatusGate, FullProfileGate)


def check_event_eligibility(user: RevelUser, event: Event) -> EventUserEligibility | None:
    """Return the first per-event gate verdict that blocks ``user`` from ``event``, if any."""
    return EligibilityService(user, event).check_gates(_PURCHASE_GATES)


def assert_events_eligible(user: RevelUser, events: t.Iterable[Event]) -> None:
    """Assert ``user`` passes the blacklist, status and full-profile gates for every event.

    Callers exempt owners and staff themselves (the normal flow's ``PrivilegedAccessGate``).

    Raises:
        UserIsIneligibleError: With the first failing verdict (400 + eligibility payload).
    """
    # ponytail: one EligibilityService (a handful of queries) per covered event, so cost grows with the
    # number of covered events. Upgrade path: build the blacklist/profile verdicts once and only
    # re-evaluate the event-specific status gate per event.
    for event in events:
        verdict = check_event_eligibility(user, event)
        if verdict is not None:
            raise UserIsIneligibleError(str(verdict.reason), verdict)


def is_blocked_by_blacklist(user: RevelUser, event: Event) -> bool:
    """Whether the blacklist gate blocks ``user`` (hard or fuzzy, honouring member/whitelist bypass).

    The blacklist is organization-wide, so any one covered event answers for all of them.
    Owners and staff are never blocked: the normal flow's ``PrivilegedAccessGate`` short-circuits
    before ``BlacklistGate``, and the pass purchase exempts them the same way.
    """
    if event.organization.is_owner_or_staff(user):
        return False
    return EligibilityService(user, event).check_gates((BlacklistGate,)) is not None


def lacks_required_membership(held_pass: HeldSeriesPass, event: Event) -> bool:
    """Whether the pass is for members only and its holder bought it as a member but is not an ACTIVE member now.

    The membership is organization-wide, so any one covered event answers for all of them. Owners and staff are
    exempt, as in the purchase. The rule of a pass can change after a sale, so it does not apply to a holder for whom
    the member register shows no standard membership at the time of the purchase. Other passes run no query.
    """
    if held_pass.series_pass.purchasable_by != TicketTier.PurchasableBy.MEMBERS:
        return False
    if is_eligible_member(held_pass.user, event.organization_id):
        return False
    if event.organization.is_owner_or_staff(held_pass.user):
        return False
    return (
        MembershipRecord.objects.active_on(held_pass.created_at)
        .filter(
            organization_id=event.organization_id,
            user_id=held_pass.user_id,
            kind=MembershipRecord.Kind.STANDARD,
        )
        .exists()
    )


def refuses_new_tickets(
    held_pass: HeldSeriesPass, events: t.Iterable[Event]
) -> t.Literal["blacklisted", "non_member"] | None:
    """Why the holder gets no new ticket now, or None. The one rule of the extension, the sweep and the backfill.

    Organization-wide and lock-free, so callers run it before the contended tier locks, with the covered events.
    The first event that still exists answers for all of them. An event deleted after the caller loaded it is passed
    over (#1869). When all are gone the answer is None: the caller's locks then find no event to issue a ticket for.
    ponytail: one EligibilityService per call; no cheaper blacklist-only entry point exists yet.
    """
    for event in events:
        try:
            blocked = is_blocked_by_blacklist(held_pass.user, event)
        except Http404:
            continue
        if blocked:
            return "blacklisted"
        return "non_member" if lacks_required_membership(held_pass, event) else None
    return None


# A covered event in these statuses gives a holder no ticket (#1494, #1645). A DRAFT event gets the ticket from the
# reconcile sweep once it is OPEN or CLOSED again. A CLOSED event keeps its holders' coverage.
NO_HOLDER_TICKET_STATUSES = (Event.EventStatus.CANCELLED, Event.EventStatus.DRAFT)


class LockedEvents(t.NamedTuple):
    """What the event row locks found: each event's status and start, the full events and the cancelled ones."""

    status: dict[UUID, str]
    start: dict[UUID, datetime]
    full: set[UUID]
    cancelled: set[UUID]

    def no_holder_ticket(self, now: datetime) -> set[UUID]:
        """The locked events that give a holder no ticket: in ``NO_HOLDER_TICKET_STATUSES``, or started."""
        return {pk for pk, status in self.status.items() if status in NO_HOLDER_TICKET_STATUSES or self.start[pk] < now}


def lock_events_and_find_full(events: t.Iterable[Event], user: RevelUser) -> LockedEvents:
    """Row-lock the events pk-ordered; return their status, the full ids and the CANCELLED ids.

    The status is read under the lock: ``update_status`` locks the event row first, so it cannot change
    until the caller commits. A status read before the lock can be stale (#1496). A cancelled event gets
    no ticket, so its capacity is not counted.

    Must run inside a transaction, after the caller's pass and tier locks.
    """
    locked = (
        Event.objects.select_for_update(of=("self",))
        .select_related("venue")
        .defer("checkboxes")
        .filter(pk__in=[event.pk for event in events])
        .order_by("pk")
    )
    result = LockedEvents(status={}, start={}, full=set(), cancelled=set())
    for event in locked:
        result.status[event.pk] = event.status
        result.start[event.pk] = event.start
        if event.status == Event.EventStatus.CANCELLED:
            result.cancelled.add(event.pk)
            continue
        cap = event.effective_capacity
        # Counted without per-row locks: the Event row lock above serializes every writer that adds a
        # ticket or offer, and locking each ticket row of N events would deadlock with cancellations.
        # ponytail: exclude_own_offer=False counts the buyer's own pending waitlist offer like anyone else's
        # (conservative, never oversells). Claiming the offer would be the alternative. After commit, the pass
        # ticket removes the buyer's waitlist row, which ends that offer and releases its seat (#1311).
        if cap and event_seats_available(event, user, cap, exclude_own_offer=False, lock_rows=False) <= 0:
            result.full.add(event.pk)
    return result
