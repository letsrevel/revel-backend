"""Write-time rules for the event's check-in window (#1996).

Without an explicit opening time, check-in opens ``check_in_lead_minutes`` before the event start.
``TicketTier.effective_check_in_window`` resolves the window; this module only refuses an edit of an
event or a tier that leaves it empty.
It is pure utility: it touches models only, never services, so it is safe to import from ``events.models``.
"""

import typing as t
from datetime import datetime

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from events.suppression import is_check_in_window_rules_suppressed
from events.utils import format_event_datetime

if t.TYPE_CHECKING:
    from events.models import Event, TicketTier

DEFAULT_CHECK_IN_LEAD_MINUTES = 60
MAX_CHECK_IN_LEAD_MINUTES = 24 * 60

_WINDOW_FIELDS = frozenset({"start", "end", "check_in_starts_at", "check_in_ends_at", "check_in_lead_minutes"})


def assert_event_change_keeps_check_in_open(event: "Event", *, exclude: t.Collection[str]) -> None:
    """Refuse an edit that leaves the event, or one of its tiers, without any time to check in.

    Only for an opening that comes from the lead time: ``Event.clean`` compares two explicit times. A window that
    was already empty does not block the edit, so an old row can still be edited, published and cancelled; only a
    new closing time must then be valid. A copy keeps the window of its source (``suppress_check_in_window_rules``).

    Args:
        event: the event being validated.
        exclude: the fields that this save does not write.

    Raises:
        DjangoValidationError: keyed on ``check_in_ends_at``, ``check_in_lead_minutes`` or ``end``.
    """
    # The admin validates the other fields also when the start is missing.
    if event.start is None or event.check_in_starts_at is not None or not _WINDOW_FIELDS - set(exclude):
        return
    if is_check_in_window_rules_suppressed():
        return
    if _is_empty(event) and _is_new_or_was_open(event) and _a_tier_uses_the_event_window(event):
        field = "check_in_lead_minutes" if event.check_in_ends_at is None else "check_in_ends_at"
        raise DjangoValidationError(
            {
                field: str(
                    _(
                        "Check-in ends at {ends_at}, but it opens at {opens_at}. "
                        "Set a later check-in end time, or open check-in earlier."
                    )
                ).format(
                    ends_at=format_event_datetime(event.check_in_ends_at or event.end, event),
                    opens_at=format_event_datetime(event.check_in_opens_at, event),
                )
            }
        )
    if not event._state.adding:
        _assert_tiers_stay_open(event)


def assert_tier_has_time_to_check_in(tier: "TicketTier") -> None:
    """Refuse a new tier, or a change of its offsets, that leaves it without any time to check in.

    A tier without offsets takes the event window, which can be empty: ``Event`` accepts an early closing time when
    each of its tiers has an offset. A window that was already empty does not block other edits of the tier.

    Raises:
        DjangoValidationError: keyed on ``check_in_closes_offset``.
    """
    # The admin also validates a tier whose form has no event, or whose event has no start or end yet.
    event = getattr(tier, "event", None)
    if event is None or event.start is None or (event.end is None and event.check_in_ends_at is None):
        return
    if is_check_in_window_rules_suppressed():
        return
    opens_at, closes_at = tier.effective_check_in_window()
    if closes_at > opens_at:
        return
    offsets = (tier.check_in_opens_offset, tier.check_in_closes_offset)
    if offsets == (None, None) and not _is_empty(event):
        return
    if not tier._state.adding:
        stored = type(tier)._base_manager.filter(pk=tier.pk)
        if stored.values_list("check_in_opens_offset", "check_in_closes_offset").first() == offsets:
            return
    raise _tier_error("check_in_closes_offset", tier, opens_at, closes_at)


def _assert_tiers_stay_open(event: "Event") -> None:
    """Check the tiers that take one side of their window from the event."""
    one_side = Q(check_in_opens_offset__isnull=True) ^ Q(check_in_closes_offset__isnull=True)
    # The related manager sets ``tier.event`` to this instance, so the resolver sees the new values.
    for tier in event.ticket_tiers.filter(one_side):
        opens_at, closes_at = tier.effective_check_in_window()
        if closes_at > opens_at:
            continue
        stored = _stored(event)
        if stored is not None:
            tier.event = stored
            stored_opens_at, stored_closes_at = tier.effective_check_in_window()
            if stored_closes_at <= stored_opens_at:
                continue  # it was empty before this edit
            tier.event = event
        if tier.check_in_closes_offset is not None:
            field = "check_in_lead_minutes"
        else:
            field = "end" if event.check_in_ends_at is None else "check_in_ends_at"
        raise _tier_error(field, tier, opens_at, closes_at)


def _tier_error(field: str, tier: "TicketTier", opens_at: datetime, closes_at: datetime) -> DjangoValidationError:
    return DjangoValidationError(
        {
            field: str(
                _(
                    "Check-in for {tier} ends at {ends_at}, but it opens at {opens_at}. "
                    "Open check-in earlier, or set a later check-in end time for this ticket tier."
                )
            ).format(
                tier=tier.name,
                ends_at=format_event_datetime(closes_at, tier.event),
                opens_at=format_event_datetime(opens_at, tier.event),
            )
        }
    )


def _is_empty(event: "Event") -> bool:
    """Whether the event window has no time in it.

    Without a closing time the event end closes check-in. ``Event.clean`` refuses an end before the start, so only
    a lead of 0 with an end equal to the start is empty. An explicit opening after the event end is not judged.
    """
    if event.check_in_ends_at is None:
        return event.check_in_starts_at is None and event.check_in_lead_minutes == 0 and event.end == event.start
    return event.check_in_ends_at <= event.check_in_opens_at


def _is_new_or_was_open(event: "Event") -> bool:
    """False when the stored window was already empty and this save keeps its closing time."""
    stored = _stored(event)
    return stored is None or stored.check_in_ends_at != event.check_in_ends_at or not _is_empty(stored)


def _a_tier_uses_the_event_window(event: "Event") -> bool:
    """False when each tier has an offset: no tier takes both sides, and ``_assert_tiers_stay_open`` checks one side."""
    if event._state.adding:
        return True
    tiers = event.ticket_tiers.all()
    own_offset_unset = tiers.filter(check_in_opens_offset__isnull=True, check_in_closes_offset__isnull=True)
    return own_offset_unset.exists() or not tiers.exists()


def _stored(event: "Event") -> "Event | None":
    return None if event._state.adding else type(event)._base_manager.filter(pk=event.pk).first()
