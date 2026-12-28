"""The waitlist position that a person sees follows the order of the offers."""

import datetime as dt
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventInvitation, EventRSVP, EventWaitList, WaitlistOffer
from events.service.event_manager.service import EligibilityService
from events.utils.waitlist import in_turn_order, turn_position

pytestmark = pytest.mark.django_db


@pytest.fixture
def full_event(event: Event, revel_user_factory: RevelUserFactory) -> Event:
    """A full RSVP event with an open waitlist."""
    event.start = timezone.now() + dt.timedelta(days=1)
    event.end = event.start + dt.timedelta(hours=2)
    event.max_attendees = 1
    event.requires_ticket = False
    event.waitlist_open = True
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.waitlist_batch_size = 1
    event.save()
    EventRSVP.objects.create(event=event, user=revel_user_factory(), status=EventRSVP.RsvpStatus.YES)
    return event


def _join(event: Event, user: RevelUser, minute: int) -> None:
    """Put ``user`` on the waitlist with a join date ``minute`` minutes after a fixed start."""
    entry = EventWaitList.objects.create(event=event, user=user)
    start = event.start - dt.timedelta(days=30)
    EventWaitList.objects.filter(pk=entry.pk).update(created_at=start + dt.timedelta(minutes=minute))


def _ended_offer(event: Event, user: RevelUser, expires_at: dt.datetime) -> None:
    WaitlistOffer.objects.create(
        event=event,
        user=user,
        status=WaitlistOffer.WaitlistOfferStatus.EXPIRED,
        expires_at=expires_at,
        batch_id=uuid.uuid4(),
    )


def _shown_position(event: Event, user: RevelUser) -> int | None:
    eligibility = EligibilityService(user, Event.objects.get(pk=event.pk)).check_eligibility()
    assert eligibility.allowed is False
    return eligibility.waitlist_position


def test_a_person_moves_back_after_the_own_offer_ended(full_event: Event, revel_user_factory: RevelUserFactory) -> None:
    """The first person on the list is behind the others after the own offer ended."""
    users = [revel_user_factory() for _ in range(3)]
    for number, user in enumerate(users):
        _join(full_event, user, number)
    _ended_offer(full_event, users[0], timezone.now() - dt.timedelta(hours=1))

    assert [_shown_position(full_event, user) for user in users] == [3, 1, 2]


def test_every_position_matches_the_order_of_the_offers(
    full_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """Equal end times go by join date, and equal join dates by the key of the entry."""
    old_end = timezone.now() - dt.timedelta(days=2)
    new_end = timezone.now() - dt.timedelta(days=1)
    # (join minute, end of the ended offer)
    rows: list[tuple[int, dt.datetime | None]] = [
        (0, new_end),
        (1, None),
        (2, new_end),
        (3, old_end),
        (1, None),
        (5, new_end),
        (5, new_end),
    ]
    users = [revel_user_factory() for _ in rows]
    for user, (minute, ended) in zip(users, rows, strict=True):
        _join(full_event, user, minute)
        if ended is not None:
            _ended_offer(full_event, user, ended)
    order = [entry.user_id for entry in in_turn_order(EventWaitList.objects.filter(event=full_event), full_event)]

    positions = {user.id: _shown_position(full_event, user) for user in users}

    assert positions == {user_id: number for number, user_id in enumerate(order, start=1)}
    # The fixed part of the order; each tied pair takes two places in the order of the entry keys.
    assert {positions[users[1].id], positions[users[4].id]} == {1, 2}
    assert [positions[users[number].id] for number in (3, 0, 2)] == [3, 4, 5]
    assert {positions[users[5].id], positions[users[6].id]} == {6, 7}


@pytest.mark.parametrize(("batch_size", "expected"), [(1, [1, 2, 3]), (0, [3, 1, 2])], ids=["lottery", "batch-0"])
def test_a_lottery_shows_the_place_by_join_date(
    full_event: Event, revel_user_factory: RevelUserFactory, batch_size: int, expected: list[int]
) -> None:
    """A lottery has no order. With batch size 0 there is no draw, so the turn order counts."""
    Event.objects.filter(pk=full_event.pk).update(waitlist_lottery_mode=True, waitlist_batch_size=batch_size)
    users = [revel_user_factory() for _ in range(3)]
    for number, user in enumerate(users):
        _join(full_event, user, number)
    _ended_offer(full_event, users[0], timezone.now() - dt.timedelta(hours=1))

    assert [_shown_position(full_event, user) for user in users] == expected


def test_no_position_without_an_entry(full_event: Event, revel_user_factory: RevelUserFactory) -> None:
    """An ended offer alone gives no place."""
    _join(full_event, revel_user_factory(), 0)
    outsider = revel_user_factory()
    _ended_offer(full_event, outsider, timezone.now() - dt.timedelta(hours=1))

    assert turn_position(full_event, outsider) is None


def test_a_person_who_cannot_attend_does_not_count(full_event: Event, revel_user_factory: RevelUserFactory) -> None:
    """On a private event a person without an invitation is not ahead of an invited one."""
    Event.objects.filter(pk=full_event.pk).update(event_type=Event.EventType.PRIVATE)
    uninvited, invited = revel_user_factory(), revel_user_factory()
    for number, user in enumerate((uninvited, invited)):
        _join(full_event, user, number)
    EventInvitation.objects.create(event=full_event, user=invited)

    assert _shown_position(full_event, invited) == 1


@pytest.mark.parametrize("ended", [True, False], ids=["had-an-offer", "fresh"])
def test_the_position_queries_do_not_grow_with_the_waitlist(
    full_event: Event, revel_user_factory: RevelUserFactory, ended: bool
) -> None:
    """A short and a long waitlist cost the same number of queries."""
    me = revel_user_factory()
    _join(full_event, me, 100)
    if ended:
        _ended_offer(full_event, me, timezone.now() - dt.timedelta(hours=1))

    def measure(others: int, first_minute: int) -> tuple[int | None, int]:
        for number in range(others):
            user = revel_user_factory()
            _join(full_event, user, first_minute + number)
            _ended_offer(full_event, user, timezone.now() - dt.timedelta(days=1))
        with CaptureQueriesContext(connection) as queries:
            position = turn_position(full_event, me)
        return position, len(queries)

    short, long = measure(1, 0), measure(10, 10)

    assert short == ((2, 4) if ended else (1, 4))
    assert long == ((12, 4) if ended else (1, 4))
