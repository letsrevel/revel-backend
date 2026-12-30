"""The checkbox texts that a person accepts with a check-in (#2072).

The email shows them, so they are frozen when the email is queued: a later edit changes nothing for this person.
Only required boxes: a check-in is no free yes to an optional one.
"""

import typing as t
from datetime import datetime
from uuid import UUID

from events.models import CheckboxText, Event, MembershipRecordAcceptanceMethod, TicketDayMember, TicketTier
from events.models.checkbox import CheckboxAnswer
from events.service.checkbox_service import CheckboxScope
from events.service.guest_checkbox_service import store_shown_texts
from events.utils.checkboxes import checkbox_id


def freeze(row: TicketDayMember, event: Event, tier: TicketTier) -> None:
    """Set ``row.shown_texts`` from the current required boxes of the event and the tier. The caller saves the row.

    Args:
        row: The locked row.
        event: The event, with its current boxes.
        tier: The tier of the ticket, with its current boxes.
    """
    answers = [
        CheckboxAnswer(
            scope="event" if scope.tier_id is None else "tier",
            event_id=str(scope.event_id),
            tier_id=None if scope.tier_id is None else str(scope.tier_id),
            tier_name=scope.tier_name,
            text=box["text"],
            required=True,
            accepted=True,
        )
        for scope in (CheckboxScope.for_event(event), CheckboxScope.for_tier(tier))
        for box in scope.boxes
        if box["required"]
    ]
    store_shown_texts(answers)
    row.shown_texts = [
        {
            "scope": answer["scope"],
            "event_id": answer["event_id"],
            "tier_id": answer["tier_id"],
            "tier_name": answer["tier_name"],
            "checkbox_id": str(checkbox_id(answer["text"])),
        }
        for answer in answers
    ]


def _texts_by_id(row: TicketDayMember) -> dict[UUID, str]:
    ids = {UUID(entry["checkbox_id"]) for entry in row.shown_texts}
    return dict(CheckboxText.objects.filter(pk__in=ids).values_list("pk", "text")) if ids else {}


def shown(row: TicketDayMember) -> list[str]:
    """The frozen texts in display order (event, then tier), each text once."""
    texts = _texts_by_id(row)
    return list(dict.fromkeys(texts[UUID(entry["checkbox_id"])] for entry in row.shown_texts))


def register_entries(
    row: TicketDayMember, accepted_at: datetime, method: MembershipRecordAcceptanceMethod
) -> list[dict[str, t.Any]]:
    """The entries for ``MembershipRecord.accepted_checkboxes``: a full copy of each text, with time and method."""
    texts = _texts_by_id(row)
    return [
        {
            "scope": entry["scope"],
            "event_id": entry["event_id"],
            "tier_id": entry["tier_id"],
            "tier_name": entry["tier_name"],
            "text": texts[UUID(entry["checkbox_id"])],
            "required": True,
            "accepted": True,
            "answered_at": accepted_at.isoformat(),
            "accepted_via": method.value,
        }
        for entry in row.shown_texts
    ]
