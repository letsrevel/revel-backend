"""The checkboxes of the events and tiers that a series pass covers (#2071).

A pass is one purchase of many events. The buyer answers one flat list, each different text once (equal texts
have equal ids), and the stored row has one entry per event and per tier.
"""

import typing as t
from uuid import UUID

from events.models import SeriesPassTierLink
from events.service.checkbox_service import CheckboxScope


def read_scopes(series_pass_id: UUID, event_ids: t.Collection[UUID]) -> list[CheckboxScope]:
    """The scopes of the covered events: per event, in start order, the event boxes and then the tier boxes.

    One query for any number of events, and none without events. It always reads the database, so a purchase
    that calls it under the row locks sees the committed texts.

    Args:
        series_pass_id: The pass.
        event_ids: The covered events to read.

    Returns:
        Two scopes per covered event.
    """
    rows = (
        SeriesPassTierLink.objects.filter(series_pass_id=series_pass_id, event_id__in=event_ids)
        .order_by("event__start", "event_id")
        .values_list("event_id", "event__checkboxes", "tier_id", "tier__name", "tier__checkboxes")
    )
    scopes: list[CheckboxScope] = []
    for event_id, event_boxes, tier_id, tier_name, tier_boxes in rows:
        scopes.append(CheckboxScope(event_id=event_id, boxes=event_boxes))
        scopes.append(CheckboxScope(event_id=event_id, boxes=tier_boxes, tier_id=tier_id, tier_name=tier_name))
    return scopes


def union_boxes(scopes: t.Iterable[CheckboxScope]) -> list[dict[str, t.Any]]:
    """Each text once, in order of first appearance; required when any scope requires it."""
    required: dict[str, bool] = {}
    for scope in scopes:
        for box in scope.boxes:
            required[box["text"]] = required.get(box["text"], False) or box["required"]
    return [{"text": text, "required": value} for text, value in required.items()]
