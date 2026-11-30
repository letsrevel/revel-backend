"""The coverage gate of a series pass: which events a pass may cover (#1617).

A pure helper, so that both the service (``series_pass_admin_service.validate_events_coverable``) and the model
(``SeriesPassTierLink.clean``, which the Django admin runs) apply the same rule with the same messages.
"""

import typing as t

from django.utils.translation import gettext_lazy as _

if t.TYPE_CHECKING:
    from events.models import Event, EventSeries


def series_coverage_error(series: "EventSeries") -> str | None:
    """Return why no pass of this series may cover events, or None."""
    if series.recurrence_rule_id is not None:
        return str(_("Series passes are not supported on recurring series."))
    return None


def event_coverage_error(series: "EventSeries", event: "Event") -> str | None:
    """Return why a pass of ``series`` may not cover ``event``, or None.

    The event must belong to the (non-recurring) series, be OPEN, require a ticket, and be PUBLIC (neither
    invitation-only nor members-only). Admission questionnaires do not block coverage: pass purchase requires them.
    """
    if error := series_coverage_error(series):
        return error
    if event.event_series_id != series.id:
        # Generic on purpose: ``events`` may be resolved globally, so a foreign event's name must not leak.
        return str(_("Event does not belong to this series."))
    if event.status != event.EventStatus.OPEN:
        return str(_("Event '%s' is not open.") % event.name)
    if not event.requires_ticket:
        return str(_("Event '%s' does not require a ticket.") % event.name)
    if event.event_type != event.EventType.PUBLIC:
        return str(
            _("Event '%s' is invitation-only or members-only and cannot be covered by a series pass.") % event.name
        )
    return None
