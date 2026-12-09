"""Service for generic EventSeries lifecycle operations.

Recurring-specific series operations (pause/resume/generate/propagate) live in
``recurrence_service``; this module is for operations that apply to any
EventSeries, whether or not it has a recurrence rule.
"""

from django.db import transaction
from django.db.models import ProtectedError
from django.utils.translation import gettext_lazy as _

from events.exceptions import SeriesPassHasHoldersError
from events.models import Event, EventSeries, SeriesPass, Ticket, TicketTier
from events.service.pending_checkout import lock_for_cascade_delete
from events.service.sold_ticket_guard import SERIES_HAS_TICKETS_MESSAGE, refuse_delete_with_sold_tickets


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
            series.delete()
    except ProtectedError as exc:
        raise SeriesPassHasHoldersError(
            str(_("Cannot delete a series with sold series passes; cancel or delete its passes first."))
        ) from exc
