"""Carry a guest's checkbox answers from the request to the emailed confirmation (#2071).

The confirmation token holds only ids and ticks. The shown texts are in ``CheckboxText``. So the confirmation
stores what the guest saw, also after the organizer edited or removed a box.
"""

import typing as t
from uuid import UUID

from events.models import CheckboxText, TicketTier
from events.models.checkbox import CheckboxAnswer
from events.schema.guest_checkout import (
    CheckboxTick,
    GuestCheckoutGroupPayload,
    GuestRSVPJWTPayloadSchema,
    GuestTicketJWTPayloadSchema,
)
from events.service.checkbox_service import ConfirmedAnswers
from events.utils.checkboxes import checkbox_id


def _tick(entry: CheckboxAnswer) -> CheckboxTick:
    return CheckboxTick(checkbox_id(entry["text"]), entry["accepted"], entry["required"])


def event_ticks(entries: list[CheckboxAnswer]) -> list[CheckboxTick]:
    """The token ticks of the boxes of the event.

    Args:
        entries: Checked entries of a request.

    Returns:
        One tick per event entry, in the given order.
    """
    return [_tick(entry) for entry in entries if entry["tier_id"] is None]


def tier_ticks(entries: list[CheckboxAnswer], tier_id: UUID) -> list[CheckboxTick]:
    """The token ticks of the boxes of one tier.

    Args:
        entries: Checked entries of a request.
        tier_id: The tier.

    Returns:
        One tick per entry of the tier, in the given order.
    """
    return [_tick(entry) for entry in entries if entry["tier_id"] == str(tier_id)]


def store_shown_texts(entries: list[CheckboxAnswer]) -> None:
    """Keep the texts of the entries for the confirmation. No query when there are no entries.

    Args:
        entries: Checked entries of a request.
    """
    texts = {checkbox_id(entry["text"]): entry["text"] for entry in entries}
    # In id order: two checkouts that insert the same new texts must not deadlock on the unique index.
    CheckboxText.objects.bulk_create(
        [CheckboxText(id=box_id, text=texts[box_id]) for box_id in sorted(texts)], ignore_conflicts=True
    )


def confirmed_answers(
    payload: GuestRSVPJWTPayloadSchema | GuestTicketJWTPayloadSchema,
    tiers: t.Mapping[UUID, TicketTier] | None = None,
    groups: t.Sequence[GuestCheckoutGroupPayload] = (),
) -> ConfirmedAnswers | None:
    """Build the entries of a confirmation from the ticks of its token.

    Args:
        payload: The decoded token.
        tiers: The tiers of a cart, by id, for their current names.
        groups: The groups of a cart, with the ticks of each tier.

    Returns:
        The answers to store as they are, or None for a token without an answer time (one from before #2071,
        or a "no" or "maybe"). With None, the normal check runs.

    Raises:
        KeyError: A text is missing from ``CheckboxText``. The request stores every text before its token.
    """
    if payload.checkbox_answered_at is None:
        return None
    scopes: list[tuple[TicketTier | None, list[CheckboxTick]]] = [(None, payload.checkboxes)]
    scopes += [((tiers or {})[group.tier_id], group.checkboxes) for group in groups]
    ids = {tick.id for _, ticks in scopes for tick in ticks}
    texts: dict[UUID, str] = dict(CheckboxText.objects.filter(pk__in=ids).values_list("pk", "text")) if ids else {}
    entries = [
        CheckboxAnswer(
            scope="event" if tier is None else "tier",
            event_id=str(payload.event_id),
            tier_id=None if tier is None else str(tier.pk),
            tier_name="" if tier is None else tier.name,
            text=texts[tick.id],
            required=tick.required,
            accepted=tick.accepted,
        )
        for tier, ticks in scopes
        for tick in ticks
    ]
    return ConfirmedAnswers(entries=entries, answered_at=payload.checkbox_answered_at)
