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
from events.service import ticket_service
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
    """The latest date counts for an active pass."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=timezone.now() - timedelta(days=130))
    _age(covered, timedelta(days=50))

    _run()
    assert _exists(held)

    _age(covered, timedelta(days=121))
    _run()

    assert not _exists(held)


def _cancel(held: HeldSeriesPass) -> None:
    HeldSeriesPass.objects.filter(pk=held.pk).update(status=CANCELLED)


@pytest.mark.parametrize("new_event", ["upcoming", "over", "over and deleted"])
@pytest.mark.parametrize("ticket_goes_first", [True, False])
@pytest.mark.parametrize(("days", "due"), [(119, False), (121, True)])
def test_an_event_linked_after_the_cancellation_does_not_hold_the_pass(
    holder: RevelUser,
    ended_event_factory: Factory,
    committed: Commit,
    new_event: str,
    ticket_goes_first: bool,
    days: int,
    due: bool,
) -> None:
    """The series pass gets a new event for its other holders. The cancelled pass keeps its own last date."""
    covered, new = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    ticket = make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _cancel(held)
    _link(held, new)
    _age(covered, timedelta(days=days))
    if ticket_goes_first:
        covered.refresh_from_db()
        HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=covered.end)
        ticket.delete()
    if new_event != "upcoming":
        _age(new, timedelta(days=10))
    if new_event == "over and deleted":
        _delete(new, committed)

    _run()

    assert _exists(held) is not due


def test_a_cancelled_pass_waits_for_its_own_last_ticket(holder: RevelUser, ended_event_factory: Factory) -> None:
    """A later ticket of the pass wins over its stored date, also when that ticket was cancelled."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    _link(held, later)
    make_ticket(holder, older, held_pass=held)
    last = make_ticket(holder, later, held_pass=held)
    _erase(holder)
    _cancel(held)
    Ticket.objects.filter(pk=last.pk).update(status=Ticket.TicketStatus.CANCELLED)
    _age(older, timedelta(days=200))
    _age(later, timedelta(days=119))

    _run()
    older.refresh_from_db()
    assert _stored(held) == older.end
    assert _run().failed == 0  # now with the older stored date
    assert _exists(held)

    _age(later, timedelta(days=121))
    _run()
    assert not _exists(held)


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("remove", ["event", "tier"])
def test_a_cancelled_pass_keeps_the_end_of_an_unpaid_ticket_that_goes_with_its_event_or_tier(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, linked: bool, remove: str
) -> None:
    """An unpaid ticket does not stop the delete of its event or tier. Its date still counts, without a link too."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    if linked:
        _link(held, later)
    unpaid = make_ticket(holder, later, held_pass=held)
    _erase(holder)
    _cancel(held)
    Ticket.objects.filter(pk=unpaid.pk).update(status=Ticket.TicketStatus.PENDING)
    HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=timezone.now() - timedelta(days=200))
    _age(later, timedelta(days=20))

    if remove == "event":
        _delete(later, committed)
    else:
        later.refresh_from_db()
        with committed():
            delete_ticket_tier(unpaid.tier)

    assert not _exists(unpaid)
    assert _stored(held) == later.end


@pytest.mark.parametrize("linked", [True, False])
def test_a_ticket_that_staff_delete_still_counts(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit, linked: bool
) -> None:
    """The admin delete of the last ticket does not make a cancelled pass go early."""
    older, later = ended_event_factory(UPCOMING), ended_event_factory(UPCOMING)
    held = _pass(holder, older)
    if linked:
        _link(held, later)
    make_ticket(holder, older, held_pass=held)
    last = make_ticket(holder, later, held_pass=held)
    _erase(holder)
    _cancel(held)
    _age(older, timedelta(days=200))
    _age(later, timedelta(days=30))
    _run()

    with committed():
        ticket_service.delete_tickets(Ticket.objects.filter(pk=last.pk))

    later.refresh_from_db()
    assert _stored(held) == later.end
    _run()
    assert _exists(held)


def test_a_cancelled_pass_without_a_ticket_and_a_date_uses_the_links(
    holder: RevelUser, ended_event_factory: Factory, committed: Commit
) -> None:
    """Without a date of its own the pass would stay for ever, so the links date it, live and deleted."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    _erase(holder)
    _cancel(held)
    _age(covered, timedelta(days=119))
    _run()
    assert _exists(held)

    _age(covered, timedelta(days=121))
    _delete(covered, committed)
    assert _stored(held) == covered.end
    _run()

    assert not _exists(held)
