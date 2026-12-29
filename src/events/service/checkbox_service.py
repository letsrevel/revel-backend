"""Check and store the answers to the checkboxes of events and ticket tiers (#2071).

One check and one write for every path that asks. The check is pure; the callers read the boxes from the rows
they locked, so the stored text and ``required`` never come from the request.
"""

import dataclasses
import typing as t
from datetime import datetime
from uuid import UUID

from django.utils import timezone

from accounts.models import RevelUser
from events.exceptions import CheckboxChangedError, CheckboxDuplicateError, CheckboxRequiredError
from events.models import CheckboxAcceptance, Event, EventRSVP, HeldSeriesPass, TicketTier
from events.models.checkbox import CheckboxAnswer
from events.schema.checkbox import CheckboxAnswerInput
from events.utils.checkboxes import checkbox_id


@dataclasses.dataclass(frozen=True, slots=True)
class CheckboxScope:
    """The boxes of one event or of one ticket tier, as the server holds them."""

    event_id: UUID
    boxes: list[dict[str, t.Any]]  # the stored ``{"text", "required"}`` entries, in display order
    tier_id: UUID | None = None  # None: the boxes of the event
    tier_name: str = ""

    @classmethod
    def for_event(cls, event: Event) -> t.Self:
        """The boxes of an event."""
        return cls(event_id=event.pk, boxes=event.checkboxes)

    @classmethod
    def for_tier(cls, tier: TicketTier) -> t.Self:
        """The boxes of a ticket tier."""
        return cls(event_id=tier.event_id, boxes=tier.checkboxes, tier_id=tier.pk, tier_name=tier.name)


@dataclasses.dataclass(frozen=True, slots=True)
class AnsweredList:
    """One list of answers of a request, and the scopes that it answers.

    A ticket checkout has one scope per list. A series pass has one flat list for many scopes.
    """

    answers: t.Sequence[CheckboxAnswerInput]
    scopes: t.Sequence[CheckboxScope]


@dataclasses.dataclass(frozen=True, slots=True)
class ConfirmedAnswers:
    """Answers that an earlier request checked. They are stored as they are, without a new check."""

    entries: list[CheckboxAnswer]
    answered_at: datetime


def check_answers(lists: t.Sequence[AnsweredList]) -> list[CheckboxAnswer]:
    """Check the answers of one purchase or RSVP against the current boxes, and build the entries to store.

    Each error carries the concerned ids of ALL the lists. Duplicates are reported before unknown ids, and
    unknown ids before missing required boxes. An optional box that was not sent gets no entry: nothing says
    that the buyer saw it.

    Args:
        lists: Every answer list of the request, with its scopes. Give an empty answer list for a scope that
            the client did not answer, so that its required boxes refuse.

    Returns:
        The entries, in scope order and then display order. Empty when there is nothing to store.

    Raises:
        CheckboxDuplicateError: An id is twice in one list.
        CheckboxChangedError: An id is not a current box of the scopes of its list.
        CheckboxRequiredError: A required box is missing or not accepted.
    """
    duplicates: list[UUID] = []
    unknown: list[UUID] = []
    missing: list[UUID] = []
    entries: list[CheckboxAnswer] = []
    for answered in lists:
        ticks: dict[UUID, bool] = {}
        for answer in answered.answers:
            if answer.id in ticks:
                duplicates.append(answer.id)
            ticks[answer.id] = answer.accepted
        current: set[UUID] = set()
        for scope in answered.scopes:
            for box in scope.boxes:
                box_id = checkbox_id(box["text"])
                current.add(box_id)
                if box["required"] and not ticks.get(box_id, False):
                    missing.append(box_id)
                if box_id in ticks:
                    entries.append(
                        CheckboxAnswer(
                            scope="event" if scope.tier_id is None else "tier",
                            event_id=str(scope.event_id),
                            tier_id=None if scope.tier_id is None else str(scope.tier_id),
                            tier_name=scope.tier_name,
                            text=box["text"],
                            required=box["required"],
                            accepted=ticks[box_id],
                        )
                    )
        unknown.extend(box_id for box_id in ticks if box_id not in current)

    for error, ids in (
        (CheckboxDuplicateError, duplicates),
        (CheckboxChangedError, unknown),
        (CheckboxRequiredError, missing),
    ):
        if ids:
            raise error(dict.fromkeys(ids))  # each id once, in order of appearance
    return entries


def accepted_before(user: RevelUser, event: Event) -> bool:
    """Whether the stored answers of an RSVP "yes" cover every box that the event requires now.

    Only the newest answers count. An edited text has a new id, so it is not covered.

    Args:
        user: The person who said yes.
        event: The event, with its current boxes.

    Returns:
        True when every required box was accepted, or when no box is required (then without a query).
    """
    required = {checkbox_id(box["text"]) for box in event.checkboxes if box["required"]}
    if not required:
        return True
    newest = CheckboxAcceptance.objects.filter(rsvp__user=user, rsvp__event=event).order_by("-answered_at").first()
    return newest is not None and required <= {checkbox_id(a["text"]) for a in newest.answers if a["accepted"]}


def record_acceptance(
    user: RevelUser,
    answers: list[CheckboxAnswer],
    *,
    event: Event | None = None,
    rsvp: EventRSVP | None = None,
    held_pass: HeldSeriesPass | None = None,
    answered_at: datetime | None = None,
) -> CheckboxAcceptance | None:
    """Store the answers of one purchase or one RSVP "yes" as one new row.

    Args:
        user: The buyer or the person who answered.
        answers: The entries from :func:`check_answers`.
        event: The event, for a ticket purchase or an RSVP; None for a series pass.
        rsvp: The RSVP that the answers belong to.
        held_pass: The held series pass that the answers belong to.
        answered_at: When the buyer answered, if earlier than now (guest confirmation).

    Returns:
        The new row, or None (and no query) when there is nothing to store.
    """
    if not answers:
        return None
    return CheckboxAcceptance.objects.create(
        user=user,
        event=event,
        rsvp=rsvp,
        held_pass=held_pass,
        answers=answers,
        answered_at=answered_at or timezone.now(),
    )


def answers_for_ticket(answers: list[CheckboxAnswer], event_id: UUID, tier_id: UUID) -> list[CheckboxAnswer]:
    """The entries that a ticket shows: those of its event and those of its own tier.

    Args:
        answers: ``CheckboxAcceptance.answers`` of the purchase.
        event_id: The event of the ticket.
        tier_id: The tier of the ticket.

    Returns:
        The concerned entries, in stored order.
    """
    event, tier = str(event_id), str(tier_id)
    return [a for a in answers if a["event_id"] == event and a["tier_id"] in (None, tier)]
