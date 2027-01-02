"""The end of the last covered event of a held series pass, also after that event was deleted (#2100).

A kept pass of an erased account goes some time after its last covered event. The live links and tickets give that date.
When a link or a ticket is removed, its date is stored in ``HeldSeriesPass.last_covered_end``.
"""

import functools
import typing as t
from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.db.models import Case, F, Max, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from common.utils import on_commit_independent
from events.models import Event, HeldSeriesPass, SeriesPassTierLink, Ticket

CANCELLED = HeldSeriesPass.HeldSeriesPassStatus.CANCELLED


def with_last_end(passes: QuerySet[HeldSeriesPass]) -> QuerySet[HeldSeriesPass]:
    """Annotate ``last_end``, the end of the last covered event, or None for a pass that never covered an event.

    The latest of three dates counts: the linked events, the tickets and the stored date. An event that is over counts,
    cancelled or not. A future event that was cancelled will not take place, so its link counts only when no other date
    is known. Its ticket always counts: it holds the pass.

    A cancelled pass covers nothing more, but its series pass can get new links for the other holders. So only its
    tickets and its stored date count, and the links only when it has neither. A cancelled ticket that
    the erasure removed before its event ended leaves no date: the holder had no place at that event.
    """
    links = SeriesPassTierLink.objects.filter(series_pass=OuterRef("series_pass_id")).order_by().values("series_pass")
    tickets = Ticket.objects.filter(held_pass=OuterRef("pk")).order_by().values("held_pass")

    def latest(rows: QuerySet[t.Any, t.Any]) -> Subquery:
        return Subquery(rows.annotate(last=Max("event__end")).values("last"))

    covered = links.filter(~Q(event__status=Event.EventStatus.CANCELLED) | Q(event__end__lt=timezone.now()))
    # GREATEST of Postgres ignores NULL.
    return passes.annotate(own_end=Greatest(latest(tickets), "last_covered_end"), linked_end=latest(covered)).annotate(
        last_end=Coalesce(
            Case(When(status=CANCELLED, then=F("own_end")), default=Greatest("linked_end", "own_end")),
            "linked_end",
            latest(links),
        )
    )


def store_ends_of_removed_tickets(tickets: QuerySet[Ticket]) -> None:
    """Store the event ends of ``tickets`` on their passes. Call it before the delete, under the locks of the passes."""
    for pass_id, end in _ended(tickets):
        _store(HeldSeriesPass.objects.filter(pk=pass_id), end)


def store_ends_of_removed_tickets_after_commit(tickets: QuerySet[Ticket]) -> None:
    """Like :func:`store_ends_of_removed_tickets`, for a caller that holds no pass locks but tier or ticket locks.

    Call it before the delete. The write waits for the commit, as in :func:`store_end_of_removed_link`.
    """
    for pass_id, end in _ended(tickets):
        on_commit_independent(
            functools.partial(_store, HeldSeriesPass.objects.filter(pk=pass_id), end),
            "held_pass_date_store_failed",
            held_pass_id=str(pass_id),
        )


def _ended(tickets: QuerySet[Ticket]) -> list[tuple[UUID, datetime]]:
    """The passes of ``tickets`` in pk order, each with the latest event end that is over."""
    ended = tickets.filter(held_pass__isnull=False, event__end__lt=timezone.now())
    return list(ended.order_by("held_pass").values_list("held_pass").annotate(Max("event__end")))


def store_end_of_removed_link(link: SeriesPassTierLink) -> None:
    """After commit, store the event end of ``link`` on the held passes of its series pass. Call it before the delete.

    A cancelled pass that has a date of its own is left out, unless it has a ticket for the event: the link can be
    newer than the cancellation (see :func:`with_last_end`).

    The event, the tier or the link itself is deleted. An event that is not over gives no date: it never took place.
    The write waits for the commit, because the delete holds tier and event locks, and a held pass comes before them
    in the lock order.
    """
    # ponytail: no date is stored when this write fails after the commit (it is logged), or when staff point a link
    # to another event in the admin. A pass that loses its only date that way stays, and each clean-up run counts it
    # (``passes_without_event``). A pass with an older date can go early after such a failed write. A
    # cancelled pass without a ticket and a date takes the date of the first link that goes, and that of every link
    # that goes in the same transaction. A write in the
    # deleting transaction needs the pass locks before the tier locks on every delete path. Upgrade path: that, or a
    # retried task, and a receiver for the edit.
    end = Event.objects.filter(pk=link.event_id, end__lt=timezone.now()).values_list("end", flat=True).first()
    if end is None:
        return
    passes = HeldSeriesPass.objects.filter(series_pass_id=link.series_pass_id)
    # Read now: the tickets of the event go with it.
    not_covered = list(
        with_last_end(passes.filter(status=CANCELLED))
        .filter(own_end__isnull=False)  # type: ignore[misc]  # annotated
        .exclude(pk__in=Ticket.objects.filter(event=link.event_id, held_pass__isnull=False).values("held_pass"))
        .values_list("pk", flat=True)
    )
    on_commit_independent(
        functools.partial(_store, passes.exclude(pk__in=not_covered), end),
        "held_pass_date_store_failed",
        series_pass_id=str(link.series_pass_id),
    )


@transaction.atomic
def _store(passes: QuerySet[HeldSeriesPass], end: datetime) -> None:
    """Keep the later of ``end`` and the stored date. The rows are locked in pk order, as in every other path."""
    ids = list(passes.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    HeldSeriesPass.objects.filter(pk__in=ids).update(last_covered_end=Greatest("last_covered_end", Value(end)))
