"""Service for generic EventSeries lifecycle operations.

Recurring-specific series operations (pause/resume/generate/propagate) live in
``recurrence_service``; this module is for operations that apply to any
EventSeries, whether or not it has a recurrence rule.
"""

from uuid import UUID

from django.db import transaction
from django.db.models import ProtectedError
from django.utils.translation import gettext_lazy as _

from events.exceptions import SeriesPassHasHoldersError
from events.models import Event, EventSeries, SeriesPass, Ticket, TicketTier
from events.service.discount_code_service import deactivate_codes_orphaned_by_delete
from events.service.pending_checkout import lock_for_cascade_delete
from events.service.sold_ticket_guard import (
    SERIES_HAS_RSVPS_MESSAGE,
    SERIES_HAS_TICKETS_MESSAGE,
    refuse_delete_with_rsvps,
    refuse_delete_with_sold_tickets,
)


def lock_series_for_event_move(series_id: UUID | str | None, organization_id: UUID) -> None:
    """Lock the series that an event edit puts the event in, ``FOR NO KEY UPDATE`` (#1784).

    A series delete holds its series row ``FOR NO KEY UPDATE`` until commit. The foreign-key check of a move takes
    only ``FOR KEY SHARE``, which does not wait for it, so the moved event could join the cascade after the
    sold-ticket check. With this lock the move waits for the delete, or the delete waits for the move and then sees
    the moved event. Call it after the pass and tier locks and before the event row lock: the series comes between
    them in the global lock order. ``None`` or a value that is not a UUID locks nothing (the form rejects it). Only a
    series of ``organization_id`` is locked: a series of another organization is refused later by ``Event.clean``,
    and an edit must not hold another organization's series meanwhile.
    """
    if series_id is None:
        return
    try:
        pk = series_id if isinstance(series_id, UUID) else UUID(str(series_id))
    except ValueError:
        return
    list(
        EventSeries.objects.select_for_update(no_key=True, of=("self",))
        .filter(pk=pk, organization_id=organization_id)
        .values_list("pk", flat=True)
    )


def delete_event_series(series: EventSeries) -> None:
    """Permanently delete an EventSeries, refusing when an event has sold tickets or a series pass has holders.

    ``EventSeries -> SeriesPass`` cascades (``CASCADE``), but ``HeldSeriesPass.series_pass``
    is ``PROTECT`` to preserve the purchase/attendance audit trail — so a series with ANY
    held pass, even a CANCELLED one, raises ``ProtectedError`` deep in the cascade. Surfaced
    here as the same 409 ``series_pass_service.delete_series_pass`` raises for the
    single-pass case, instead of an unhandled 500.

    The cascade also removes the PENDING tickets of the series' events, so their discount code
    uses are given back and their open Stripe Checkout sessions are expired after commit.

    Args:
        series: The EventSeries to delete.

    Raises:
        EventHasTicketsError: An event of the series has an ACTIVE, CHECKED_IN or CANCELLED ticket (#1784).
            Read under the locks; the organizer cancels those events instead.
        EventHasRSVPsError: An event of the series has not ended and has a YES or MAYBE RSVP (#1817).
        SeriesPassHasHoldersError: If deleting would violate a protected FK from one of
            the series' passes' historical holder records.
    """
    try:
        # EventSeries.delete() nulls its PROTECT-ing FKs in a separate UPDATE before the
        # cascade; atomic() keeps both as one unit so a ProtectedError mid-cascade can't
        # leave the series stripped of template_event/recurrence_rule outside ATOMIC_REQUESTS.
        with transaction.atomic():
            # The cascade also removes the events' PENDING tickets: expire their open Stripe sessions
            # (after commit; a ProtectedError discards it) and give back their discount code uses. The
            # payments, tiers, the series and its events are locked first, in the global lock order.
            tickets = Ticket.objects.filter(event__event_series=series)
            lock_for_cascade_delete(
                tickets,
                tiers=TicketTier.objects.filter(event__event_series=series),
                parents=[EventSeries.objects.filter(pk=series.pk), Event.objects.filter(event_series=series)],
                passes=SeriesPass.objects.filter(event_series=series),
                lock_tickets=True,
            )
            # Read under the locks: no PENDING ticket can be confirmed before the delete (#1784).
            refuse_delete_with_sold_tickets(tickets, SERIES_HAS_TICKETS_MESSAGE)
            refuse_delete_with_rsvps(Event.objects.filter(event_series=series), SERIES_HAS_RSVPS_MESSAGE)
            deactivate_codes_orphaned_by_delete(
                series=EventSeries.objects.filter(pk=series.pk),
                events=Event.objects.filter(event_series=series),
                tiers=TicketTier.objects.filter(event__event_series=series),
            )
            series.delete()
    except ProtectedError as exc:
        raise SeriesPassHasHoldersError(
            str(
                _("This series cannot be deleted because one of its series passes was held. Cancel its events instead.")
            )
        ) from exc
