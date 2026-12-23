"""Write-time rules for the event's check-in window (#1996).

Without an explicit opening time, check-in opens ``check_in_lead_minutes`` before the event start.
``TicketTier.effective_check_in_window`` resolves the window; this module only refuses an edit that leaves it empty.
It is pure utility: it touches models only, never services, so it is safe to import from ``events.models``.
"""

import typing as t

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _

from events.suppression import is_check_in_window_rules_suppressed
from events.utils import format_event_datetime

if t.TYPE_CHECKING:
    from events.models import Event

DEFAULT_CHECK_IN_LEAD_MINUTES = 60
MAX_CHECK_IN_LEAD_MINUTES = 24 * 60

_WINDOW_FIELDS = frozenset({"start", "check_in_starts_at", "check_in_ends_at", "check_in_lead_minutes"})


def assert_event_change_keeps_check_in_open(event: "Event", *, exclude: t.Collection[str]) -> None:
    """Refuse an edit that leaves the event, or one of its tiers, without any time to check in.

    Only for an opening that comes from the lead time: ``Event.clean`` compares two explicit times. A window that
    was already empty does not block the edit, so an old row can still be edited, published and cancelled; only a
    new closing time must then be valid. A copy keeps the window of its source (``suppress_check_in_window_rules``).

    Args:
        event: the event being validated.
        exclude: the fields that this save does not write.

    Raises:
        DjangoValidationError: keyed on ``check_in_ends_at`` or ``check_in_lead_minutes``.
    """
    # The admin validates the other fields also when the start is missing.
    if event.start is None or event.check_in_starts_at is not None or not _WINDOW_FIELDS - set(exclude):
        return
    if is_check_in_window_rules_suppressed():
        return
    if _is_empty(event) and _is_new_or_was_open(event) and _a_tier_uses_the_event_window(event):
        raise DjangoValidationError(
            {
                "check_in_ends_at": str(
                    _(
                        "Check-in ends at {ends_at}, but it opens at {opens_at}. "
                        "Set a later check-in end time, or open check-in earlier."
                    )
                ).format(
                    ends_at=format_event_datetime(event.check_in_ends_at, event),
                    opens_at=format_event_datetime(event.check_in_opens_at, event),
                )
            }
        )
    if not event._state.adding:
        _assert_tiers_stay_open(event)


def _assert_tiers_stay_open(event: "Event") -> None:
    """Check the tiers that close at their own time but open with the event."""
    # The related manager sets ``tier.event`` to this instance, so the resolver sees the new values.
    for tier in event.ticket_tiers.filter(check_in_opens_offset__isnull=True, check_in_closes_offset__isnull=False):
        opens_at, closes_at = tier.effective_check_in_window()
        if closes_at > opens_at:
            continue
        stored = _stored(event)
        if stored is not None:
            tier.event = stored
            stored_opens_at, stored_closes_at = tier.effective_check_in_window()
            if stored_closes_at <= stored_opens_at:
                continue  # it was empty before this edit
        raise DjangoValidationError(
            {
                "check_in_lead_minutes": str(
                    _(
                        "Check-in for {tier} ends at {ends_at}, but it opens at {opens_at}. "
                        "Open check-in earlier, or set a later check-in end time for this ticket tier."
                    )
                ).format(
                    tier=tier.name,
                    ends_at=format_event_datetime(closes_at, event),
                    opens_at=format_event_datetime(opens_at, event),
                )
            }
        )


def _is_empty(event: "Event") -> bool:
    return event.check_in_ends_at is not None and event.check_in_ends_at <= event.check_in_opens_at


def _is_new_or_was_open(event: "Event") -> bool:
    """False when the stored window was already empty and this save keeps its closing time."""
    stored = _stored(event)
    return stored is None or stored.check_in_ends_at != event.check_in_ends_at or not _is_empty(stored)


def _a_tier_uses_the_event_window(event: "Event") -> bool:
    """False when each tier sets its own opening or closing time, so the event window decides for none of them."""
    if event._state.adding:
        return True
    tiers = event.ticket_tiers.all()
    own_offset_unset = tiers.filter(check_in_opens_offset__isnull=True, check_in_closes_offset__isnull=True)
    return own_offset_unset.exists() or not tiers.exists()


def _stored(event: "Event") -> "Event | None":
    return None if event._state.adding else type(event)._base_manager.filter(pk=event.pk).first()
