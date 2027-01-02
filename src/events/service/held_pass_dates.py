"""The end of the last covered event of a held series pass, also after that event was deleted (#2100).

A kept pass of an erased account goes some time after its last covered event. The live links and tickets give that date.
When a link or a ticket is removed, its date is stored in ``HeldSeriesPass.last_covered_end``.
"""

import functools
import typing as t
from datetime import datetime

from django.db.models import Max, OuterRef, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from common.utils import on_commit_independent
from events.models import Event, HeldSeriesPass, SeriesPassTierLink, Ticket


def with_last_end(passes: QuerySet[HeldSeriesPass]) -> QuerySet[HeldSeriesPass]:
    """Annotate ``last_end``, the end of the last covered event, or None for a pass that never covered an event.

    The latest of three dates counts: the linked events, the tickets and the stored date. A cancelled event is not
    covered (``SeriesPass.covered_tier_links``), so its live link counts only when no other date is known. Its ticket
    always counts: it holds the pass.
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
        _store(HeldSeriesPass.objects.filter(pk=pass_id), end)


def store_end_of_removed_link(link: SeriesPassTierLink) -> None:
    """After commit, store the event end of ``link`` on every held pass of its series pass. Call it before the delete.

    The event, the tier or the link itself is deleted. An event that is not over gives no date: it never took place.
    The write waits for the commit, because the delete holds tier and event locks, and a held pass comes before them
    in the lock order.
    """
    # ponytail: no date is stored when this write fails after the commit (it is logged), when staff point a link to
    # another event in the admin, or when they delete a ticket by hand that has no link. A pass that loses its only date
    # that way stays, and each clean-up run counts it (``passes_without_event``). Upgrade path: a retried task, and
    # receivers for these two edits.
    end = Event.objects.filter(pk=link.event_id, end__lt=timezone.now()).values_list("end", flat=True).first()
    if end is None:
        return
    on_commit_independent(
        functools.partial(_store, HeldSeriesPass.objects.filter(series_pass_id=link.series_pass_id), end),
        "held_pass_date_store_failed",
        series_pass_id=str(link.series_pass_id),
    )


def _store(passes: QuerySet[HeldSeriesPass], end: datetime) -> None:
    """Keep the later of ``end`` and the stored date.

    A cancelled event counts here too. So a pass can stay longer, until 120 days after that event at most, but it never
    goes too early and never stays without a date.
    """
    passes.update(last_covered_end=Greatest("last_covered_end", Value(end)))
