"""The end of the last covered event of a held series pass, also after that event was deleted (#2100).

A kept pass of an erased account goes some time after its last covered event. The live links and tickets give that date.
When a link or a ticket is removed, its date is stored in ``HeldSeriesPass.last_covered_end``.
"""

import functools
import typing as t
from datetime import datetime
from uuid import UUID

from django.db.models import Max, OuterRef, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from common.utils import on_commit_independent
from events.models import Event, HeldSeriesPass, SeriesPassTierLink, Ticket


def with_last_end(passes: QuerySet[HeldSeriesPass]) -> QuerySet[HeldSeriesPass]:
    """Annotate ``last_end``, the end of the last covered event, or None for a pass that never covered an event.

    The latest of three dates counts: the linked events, the tickets and the stored date. A cancelled event is not
    covered (``SeriesPass.covered_tier_links``), so its link counts only when no other date is known. Its ticket always
    counts: it holds the pass.
    """
    links = SeriesPassTierLink.objects.filter(series_pass=OuterRef("series_pass_id")).order_by().values("series_pass")
    tickets = Ticket.objects.filter(held_pass=OuterRef("pk")).order_by().values("held_pass")

    def latest(rows: QuerySet[t.Any, t.Any]) -> Subquery:
        return Subquery(rows.annotate(last=Max("event__end")).values("last"))

    covered = links.exclude(event__status=Event.EventStatus.CANCELLED)
    # GREATEST of Postgres ignores NULL.
    return passes.annotate(
        last_end=Coalesce(Greatest(latest(covered), latest(tickets), "last_covered_end"), latest(links))
    )


def store_ends_of_removed_tickets(tickets: QuerySet[Ticket]) -> None:
    """Store the event ends of ``tickets`` on their passes. Call it before the delete, under the locks of the passes."""
    ended = tickets.filter(held_pass__isnull=False, event__end__lt=timezone.now())
    for pass_id, end in list(ended.order_by().values_list("held_pass").annotate(Max("event__end"))):
        _store(pass_id, end)


def store_end_of_removed_link(link: SeriesPassTierLink) -> None:
    """After commit, store the event end of ``link`` on every held pass of its series pass. Call it before the delete.

    The event, the tier or the link itself is deleted. An event that is not over gives no date: it never took place.
    The write waits for the commit, because the delete holds tier and event locks, and a held pass comes before them
    in the lock order.
    """
    event = Event.objects.filter(pk=link.event_id, end__lt=timezone.now()).values_list("end", "status").first()
    if event is None:
        return
    end, status = event
    on_commit_independent(
        functools.partial(_store_for_holders, link.series_pass_id, end, status == Event.EventStatus.CANCELLED),
        "held_pass_date_store_failed",
        series_pass_id=str(link.series_pass_id),
    )


def _store_for_holders(series_pass_id: UUID, end: datetime, cancelled: bool) -> None:
    """Store ``end`` on the held passes of one series pass; for a cancelled event, only where no other date is known."""
    passes = HeldSeriesPass.objects.filter(series_pass_id=series_pass_id)
    if cancelled:
        passes = with_last_end(passes).filter(last_end__isnull=True)  # type: ignore[misc]
    for pass_id in list(passes.order_by("pk").values_list("pk", flat=True)):
        _store(pass_id, end)


def _store(pass_id: UUID, end: datetime) -> None:
    HeldSeriesPass.objects.filter(pk=pass_id).update(last_covered_end=Greatest("last_covered_end", Value(end)))
