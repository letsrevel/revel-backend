"""Write-time rules for the event's check-in window (#1996).

Without an explicit opening time, check-in opens ``check_in_lead_minutes`` before the event start.
``TicketTier.effective_check_in_window`` resolves the window; this module only refuses an edit that leaves it empty.
It is pure utility: it touches models only, never services, so it is safe to import from ``events.models``.
"""

import typing as t

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _

from events.utils import format_event_datetime

if t.TYPE_CHECKING:
    from events.models import Event

DEFAULT_CHECK_IN_LEAD_MINUTES = 60
MAX_CHECK_IN_LEAD_MINUTES = 24 * 60

_EVENT_INPUTS = frozenset({"start", "check_in_starts_at", "check_in_ends_at", "check_in_lead_minutes"})
_TIER_INPUTS = frozenset({"check_in_starts_at", "check_in_lead_minutes"})


def closes_before_lead_opening(event: "Event") -> bool:
    """True when the explicit closing time is not after an opening that comes from the lead time."""
    if event.check_in_starts_at is not None or event.check_in_ends_at is None:
        return False
    return event.check_in_ends_at <= event.check_in_opens_at


def assert_event_change_keeps_check_in_open(event: "Event", *, exclude: t.Collection[str]) -> None:
    """Refuse an edit that leaves the event, or one of its tiers, without any time to check in.

    Only for an opening that comes from the lead time: ``Event.clean`` compares two explicit times. A save that
    does not write or change the window passes, so an old row with an empty window can still be edited,
    published and cancelled.

    Args:
        event: the event being validated.
        exclude: the fields that this save does not write.

    Raises:
        DjangoValidationError: keyed on ``check_in_ends_at`` or ``check_in_lead_minutes``.
    """
    if event.check_in_starts_at is not None or not _EVENT_INPUTS - set(exclude):
        return
    if closes_before_lead_opening(event) and _changed(event, _EVENT_INPUTS, exclude):
        assert event.check_in_ends_at is not None  # guaranteed by closes_before_lead_opening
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
    if event._state.adding or not _TIER_INPUTS - set(exclude) or not _changed(event, _TIER_INPUTS, exclude):
        return
    # The related manager sets ``tier.event`` to this instance, so the resolver sees the new values.
    for tier in event.ticket_tiers.filter(check_in_opens_offset__isnull=True, check_in_closes_offset__isnull=False):
        opens_at, closes_at = tier.effective_check_in_window()
        if closes_at <= opens_at:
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


def _changed(event: "Event", fields: frozenset[str], exclude: t.Collection[str]) -> bool:
    """Whether this save writes a new value to one of ``fields`` (always true for a new event)."""
    if event._state.adding:
        return True
    written = sorted(fields - set(exclude))
    stored = type(event)._base_manager.filter(pk=event.pk).values(*written).first()
    return stored is None or any(stored[field] != getattr(event, field) for field in written)
