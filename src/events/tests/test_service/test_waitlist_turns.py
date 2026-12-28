"""Whose turn is next: the order in which waitlist offers go out."""

import datetime as dt
import typing as t
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventWaitList, Organization, WaitlistOffer
from events.service import waitlist_service

pytestmark = pytest.mark.django_db

Status = WaitlistOffer.WaitlistOfferStatus


def _open_waitlist(event: Event, *, places: int = 1, batch_size: int = 1, lottery: bool = False) -> None:
    event.start = timezone.now() + dt.timedelta(days=1)
    event.end = event.start + dt.timedelta(hours=2)
    event.waitlist_open = True
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.waitlist_batch_size = batch_size
    event.waitlist_lottery_mode = lottery
    event.max_attendees = places
    event.save()


def _join(event: Event, factory: RevelUserFactory, count: int) -> list[RevelUser]:
    """Put ``count`` new people on the waitlist; they join one minute apart, in the order of the list."""
    users = [factory() for _ in range(count)]
    first = timezone.now() - dt.timedelta(days=30)
    for number, user in enumerate(users):
        entry = EventWaitList.objects.create(event=event, user=user)
        EventWaitList.objects.filter(pk=entry.pk).update(created_at=first + dt.timedelta(minutes=number))
    return users


def _offer(
    event: Event, user: RevelUser, ended: dt.timedelta, status: WaitlistOffer.WaitlistOfferStatus = Status.EXPIRED
) -> None:
    """An offer whose ``expires_at`` is ``ended`` from now (negative: in the past)."""
    WaitlistOffer.objects.create(
        event=event, user=user, status=status, expires_at=timezone.now() + ended, batch_id=uuid.uuid4()
    )


def _process(event: Event) -> set[uuid.UUID]:
    """Run the selection; return who holds a pending offer now."""
    result = waitlist_service.process_waitlist_for_event(event.id)
    assert result.status == "ok", result
    return set(WaitlistOffer.objects.filter(event=event, status=Status.PENDING).values_list("user_id", flat=True))


def _ids(*users: RevelUser) -> set[uuid.UUID]:
    return {user.id for user in users}


def test_the_turn_rotates(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """With one place, the offer goes to 1, 2, 3 and then 1, 2, 3 again."""
    _open_waitlist(event)
    first, second, third = _join(event, revel_user_factory, 3)
    start = timezone.now() - dt.timedelta(hours=1)
    turns = []

    for round_number in range(6):
        (holder,) = _process(event)
        turns.append(holder)
        WaitlistOffer.objects.filter(event=event, status=Status.PENDING).update(
            status=Status.EXPIRED, expires_at=start + dt.timedelta(minutes=round_number)
        )

    assert turns == [first.id, second.id, third.id] * 2


@pytest.mark.parametrize(("batch_size", "places"), [(2, 2), (0, 2), (5, 2)], ids=["batch", "open-mode", "capped"])
def test_people_without_an_ended_offer_go_first(
    event: Event, revel_user_factory: RevelUserFactory, batch_size: int, places: int
) -> None:
    """People who joined later but had no offer come before earlier people whose offer ended."""
    _open_waitlist(event, places=places, batch_size=batch_size)
    early_one, early_two, late_one, late_two = _join(event, revel_user_factory, 4)
    for user in (early_one, early_two):
        _offer(event, user, -dt.timedelta(hours=1))

    assert _process(event) == _ids(late_one, late_two)


def test_an_offer_that_ended_early_comes_after_one_that_ran_out(
    event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """An ended offer with a later end time puts the person behind one whose offer ran out."""
    _open_waitlist(event)
    ended_early, ran_out = _join(event, revel_user_factory, 2)
    _offer(event, ended_early, dt.timedelta(hours=5))
    _offer(event, ran_out, -dt.timedelta(hours=1))

    assert _process(event) == _ids(ran_out)


def test_the_latest_ended_offer_counts(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """A person with several ended offers is sorted by the newest one."""
    _open_waitlist(event)
    twice, once = _join(event, revel_user_factory, 2)
    _offer(event, twice, -dt.timedelta(days=3))
    _offer(event, twice, -dt.timedelta(hours=1))
    _offer(event, once, -dt.timedelta(days=1))

    assert _process(event) == _ids(once)


def test_equal_end_times_go_by_join_date(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """Two offers that ended at the same time: the person who joined first is next."""
    _open_waitlist(event)
    _join(event, revel_user_factory, 2)
    # The entry with the higher key joins first, so an order by key alone gets it wrong.
    low_key, high_key = EventWaitList.objects.filter(event=event).order_by("pk")
    EventWaitList.objects.filter(pk=high_key.pk).update(created_at=timezone.now() - dt.timedelta(days=60))
    ended = timezone.now() - dt.timedelta(hours=1)
    for entry in (low_key, high_key):
        _offer(event, entry.user, -dt.timedelta(hours=1))
    WaitlistOffer.objects.filter(event=event).update(expires_at=ended)

    assert _process(event) == _ids(high_key.user)


def test_an_ended_offer_for_another_event_does_not_count(
    event: Event, organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """The turn is per event."""
    _open_waitlist(event)
    other = Event.objects.create(
        organization=organization, name="Other", slug="other", start=event.start, end=event.end
    )
    first, _second = _join(event, revel_user_factory, 2)
    _offer(other, first, -dt.timedelta(hours=1))

    assert _process(event) == _ids(first)


def test_a_claimed_offer_is_not_an_ended_offer(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """Only EXPIRED offers move a person back."""
    _open_waitlist(event)
    first, _second = _join(event, revel_user_factory, 2)
    _offer(event, first, -dt.timedelta(hours=1), status=Status.CLAIMED)

    assert _process(event) == _ids(first)


@pytest.mark.parametrize("pick", ["first", "last"])
@pytest.mark.parametrize(
    ("ended", "fresh", "batch", "fresh_drawn", "ended_drawn"),
    [(2, 2, 2, 2, 0), (3, 2, 3, 2, 1), (2, 3, 2, 2, 0)],
    ids=["all-fresh", "filled-from-the-others", "more-fresh-than-places"],
)
def test_the_lottery_draws_people_without_an_ended_offer_first(
    event: Event,
    revel_user_factory: RevelUserFactory,
    monkeypatch: pytest.MonkeyPatch,
    pick: str,
    ended: int,
    fresh: int,
    batch: int,
    fresh_drawn: int,
    ended_drawn: int,
) -> None:
    """Whatever the draw picks, nobody with an ended offer is drawn while a fresh person is left."""

    def sample(population: t.Sequence[t.Any], k: int) -> list[t.Any]:
        return list(population)[:k] if pick == "first" else list(population)[len(population) - k :]

    monkeypatch.setattr("events.service.waitlist_service.random.sample", sample)
    _open_waitlist(event, places=batch, batch_size=batch, lottery=True)
    users = _join(event, revel_user_factory, ended + fresh)
    had_a_turn, without = users[:ended], users[ended:]
    for user in had_a_turn:
        _offer(event, user, -dt.timedelta(hours=1))

    offered = _process(event)

    assert len(offered) == batch
    assert len(offered & _ids(*without)) == fresh_drawn
    assert len(offered & _ids(*had_a_turn)) == ended_drawn


def test_the_cutoff_batch_still_selects_everybody(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """After the cutoff date the people with an ended offer get an offer too."""
    _open_waitlist(event)
    event.waitlist_cutoff_date = timezone.now() - dt.timedelta(minutes=5)
    event.save()
    users = _join(event, revel_user_factory, 3)
    for user in users[:2]:
        _offer(event, user, -dt.timedelta(hours=1))

    assert _process(event) == _ids(*users)


@pytest.mark.parametrize("lottery", [False, True], ids=["in-order", "lottery"])
def test_the_selection_queries_do_not_grow_with_the_waitlist(
    event: Event, revel_user_factory: RevelUserFactory, lottery: bool
) -> None:
    """One offer costs the same number of queries for a short and a long history."""
    _open_waitlist(event, lottery=lottery)

    def measure(people: int, ended_each: int) -> int:
        for user in _join(event, revel_user_factory, people):
            for number in range(ended_each):
                _offer(event, user, -dt.timedelta(hours=number + 1))
        with CaptureQueriesContext(connection) as queries:
            assert len(_process(event)) == 1
        WaitlistOffer.objects.filter(event=event, status=Status.PENDING).update(
            status=Status.EXPIRED, expires_at=timezone.now()
        )
        return len(queries)

    assert measure(people=2, ended_each=1) == measure(people=8, ended_each=3)
