"""A kept pass goes on time when its tickets, events or tier links were removed before (#2100)."""

import typing as t
from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, SeriesPassTierLink, Ticket
from events.service import kept_holdings_cleanup as cleanup
from events.service.event_update_service import delete_event
from events.service.ticket_tier_deletion_service import delete_ticket_tier
from events.tests.test_account_erasure.conftest import make_ticket
from events.tests.test_account_erasure.test_kept_holdings_cleanup import (
    CANCELLED,
    UPCOMING,
    Factory,
    _age,
    _erase,
    _exists,
    _link,
    _pass,
    _run,
)

pytestmark = pytest.mark.django_db

Commit = t.Callable[..., t.ContextManager[t.Any]]


@pytest.fixture
def committed(django_capture_on_commit_callbacks: Commit) -> Commit:
    """Run the after-commit steps of the block."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


def _stored(held: HeldSeriesPass) -> datetime | None:
    return HeldSeriesPass.objects.get(pk=held.pk).last_covered_end


def _delete(event: Event, committed: Commit) -> None:
    event.refresh_from_db()
    with committed():
        delete_event(event)


def _delete_tier(event: Event, committed: Commit) -> None:
    link = SeriesPassTierLink.objects.select_related("tier").get(event=event)
    with committed():
        delete_ticket_tier(link.tier)


@pytest.mark.parametrize("remove", [_delete, _delete_tier], ids=["event", "tier"])
@pytest.mark.parametrize("ticket_goes_at", ["erasure", "run"])
def test_a_pass_goes_on_time_when_its_event_or_tier_is_deleted(
    holder: RevelUser,
    ended_event_factory: Factory,
    committed: Commit,
    ticket_goes_at: str,
    remove: t.Callable[[Event, Commit], None],
) -> None:
    """Without its ticket, the past event can be deleted with its link. The pass keeps the date."""
    covered = ended_event_factory(UPCOMING if ticket_goes_at == "run" else timedelta(days=130))
    upcoming = ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    ticket = make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _age(covered, timedelta(days=130))
    _run()
    assert (_exists(ticket), _exists(held)) == (False, True)

    HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=None)  # only the delete of the link stores it now
    remove(covered, committed)

    assert not held.series_pass.tier_links.exists()
    assert cleanup.count_passes_without_event() == 0
    _run()
    assert _exists(held)  # the series still has an upcoming event

    _age(upcoming, timedelta(days=1))
    _run()

    assert not _exists(held)
    assert not _exists(holder)


@pytest.mark.parametrize("ticket_goes_at", ["erasure", "run"])
def test_the_date_of_a_ticket_without_a_link_is_stored(
    holder: RevelUser, ended_event_factory: Factory, ticket_goes_at: str
) -> None:
    """A ticket can be the only trace of an event, when staff removed the link in the admin."""
    covered = ended_event_factory(UPCOMING if ticket_goes_at == "run" else timedelta(days=130))
    upcoming = ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered, link=False)
    make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _age(covered, timedelta(days=130))
    _run()
    assert _exists(held)
    _age(upcoming, timedelta(days=1))

    _run()

    assert not _exists(held)


@pytest.mark.parametrize(("days", "stays"), [(30, True), (121, False)])
def test_a_deleted_later_event_still_counts(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, days: int, stays: bool
) -> None:
    """The pass goes 120 days after its last event, also when that event was deleted and an older one was not."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    _link(held, later)
    _erase(holder)
    _age(older, timedelta(days=200))
    _age(later, timedelta(days=days))
    _delete(later, committed)

    _run()

    assert _exists(held) is stays


@pytest.mark.parametrize("erased_first", [True, False])
def test_the_date_is_stored_for_every_holder_without_a_run(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, erased_first: bool
) -> None:
    """The event can go before any run, and before the account is erased."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    if erased_first:
        _erase(holder)
    _age(covered, timedelta(days=121))
    _delete(covered, committed)
    if not erased_first:
        _erase(holder)

    _run()

    assert not _exists(held)


def test_a_deleted_event_that_never_took_place_gives_no_date(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit
) -> None:
    """A future event that is deleted does not extend the time of the pass."""
    covered, future = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=300))
    held = _pass(holder, covered)
    _link(held, future)
    _erase(holder)
    _age(covered, timedelta(days=121))

    _delete(future, committed)

    assert _stored(held) is None
    _run()
    assert not _exists(held)


@pytest.mark.parametrize("first", ["older", "later"])
def test_a_pass_with_only_cancelled_events_goes_after_the_latest_one(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, first: str
) -> None:
    """Both cancelled events are deleted. The latest end counts, in any order of the deletes."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    _link(held, later)
    make_ticket(holder, older, status=Ticket.TicketStatus.CANCELLED, held_pass=held)
    Event.objects.filter(pk__in=[older.pk, later.pk]).update(status=Event.EventStatus.CANCELLED)
    _erase(holder)
    _age(older, timedelta(days=130))
    _age(later, timedelta(days=20))

    for event in (older, later) if first == "older" else (later, older):
        _delete(event, committed)

    later_end = later.end
    assert _stored(held) == later_end
    _run()
    assert _exists(held)

    HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=later_end - timedelta(days=101))
    _run()
    assert not _exists(held)


@pytest.mark.parametrize("delete", [False, True])
def test_a_cancelled_event_that_is_over_counts_live_and_deleted(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, delete: bool
) -> None:
    """Two cancelled events, and only the older one is deleted. The delete of the later one changes nothing."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    _link(held, later)
    Event.objects.filter(pk__in=[older.pk, later.pk]).update(status=Event.EventStatus.CANCELLED)
    _erase(holder)
    _age(older, timedelta(days=130))
    _age(later, timedelta(days=20))
    _delete(older, committed)
    if delete:
        _delete(later, committed)

    _run()
    assert _exists(held)

    _age(later, timedelta(days=121))
    HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=timezone.now() - timedelta(days=121))
    _run()
    assert not _exists(held)


def test_the_dates_are_written_under_ordered_row_locks(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit
) -> None:
    """The write of many passes takes their locks in pk order, like an erasure, so the two cannot deadlock."""
    covered = ended_event_factory(UPCOMING)
    _pass(holder, covered)
    _age(covered, timedelta(days=1))

    with CaptureQueriesContext(connection) as queries:
        _delete(covered, committed)

    statements = [q["sql"] for q in queries if 'events_heldseriespass"' in q["sql"] and "FOR UPDATE" in q["sql"]]
    assert len(statements) == 1
    assert 'ORDER BY "events_heldseriespass"."id" ASC' in statements[0] or "ORDER BY 1 ASC" in statements[0]


def test_a_deleted_cancelled_event_keeps_its_date_while_a_future_event_is_linked(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit
) -> None:
    """The future event can be deleted later too. The pass still has a date then."""
    cancelled, future = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=300))
    held = _pass(holder, cancelled)
    _link(held, future)
    Event.objects.filter(pk=cancelled.pk).update(status=Event.EventStatus.CANCELLED)
    _erase(holder)
    _age(cancelled, timedelta(days=121))

    _delete(cancelled, committed)
    _delete(future, committed)
    _run()

    assert not _exists(held)


def test_a_live_event_that_moves_later_wins_over_the_stored_date(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """The latest date counts. A cancelled pass shows it: no upcoming event of the series holds it."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(
        status=CANCELLED, last_covered_end=timezone.now() - timedelta(days=130)
    )

    _run()
    assert _exists(held)

    _age(covered, timedelta(days=121))
    _run()

    assert not _exists(held)
