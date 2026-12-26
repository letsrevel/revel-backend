"""A poll moved away from, or to, an event during the delete of that event (#1830).

``transaction=True``: each thread uses its own connection and must see the other's real commits and lock waits,
which the rollback-wrapped default ``django_db`` transaction cannot provide.
"""

import typing as t
from unittest.mock import patch

import pytest
from django.http import Http404
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization
from events.models.mixins import ResourceVisibility
from events.service.event_update_service import delete_event
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner
from polls.exceptions import PollValidationError
from polls.models import Poll
from polls.schema import PollUpdateSchema
from polls.service import poll_service
from questionnaires.models import Questionnaire


def _poll(organization: Organization, event: Event | None) -> Poll:
    return Poll.objects.create(
        organization=organization,
        event=event,
        questionnaire=Questionnaire.objects.create(name="Poll 1830"),
        vote_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_visibility=ResourceVisibility.STAFF_ONLY,
    )


def _move(poll: Poll, event_id: t.Any) -> Poll:
    return poll_service.update_poll(poll, PollUpdateSchema(event_id=event_id))


def _collects_the_polls(sql: str) -> bool:
    return ' FROM "polls_poll"' in sql and "FOR UPDATE" not in sql


def _locks_the_event(sql: str) -> bool:
    return ' FROM "events_event"' in sql and "FOR UPDATE" in sql


@pytest.mark.django_db(transaction=True)
def test_a_poll_detached_during_the_event_delete_leaves_no_questionnaire(
    organization: Organization, event: Event
) -> None:
    """The delete has collected the poll: the detach waits and then finds no poll. Before, it left an orphan."""
    poll = _poll(organization, event)
    runner = _Runner()
    pause = _Pause(_collects_the_polls)
    runner.start("delete", lambda: delete_event(Event.objects.get(pk=event.pk)), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never collected the polls"
        detach = runner.start("detach", lambda: _move(poll, None))
        _assert_waits_on_lock(detach)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    assert isinstance(runner.outcome["detach"][1], Http404), runner.outcome["detach"]
    assert not Poll.objects.filter(pk=poll.pk).exists()
    assert not Questionnaire.objects.filter(pk=poll.questionnaire_id).exists()


@pytest.mark.django_db(transaction=True)
def test_a_poll_attached_during_the_event_delete_is_refused(organization: Organization, event: Event) -> None:
    """The attach waits for the delete and then finds no event. Before, it failed at commit."""
    poll = _poll(organization, None)
    runner = _Runner()
    pause = _Pause(_locks_the_event)
    runner.start("delete", lambda: delete_event(Event.objects.get(pk=event.pk)), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the event"
        attach = runner.start("attach", lambda: _move(poll, event.pk))
        _assert_waits_on_lock(attach)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]
    assert isinstance(runner.outcome["attach"][1], PollValidationError), runner.outcome["attach"]
    poll.refresh_from_db()
    assert poll.event_id is None


@pytest.mark.django_db(transaction=True)
def test_a_move_to_an_event_of_another_organization_does_not_lock_that_event(
    organization: Organization, event: Event, nonmember_user: RevelUser
) -> None:
    """The delete of the foreign event holds its lock: the move is refused without a wait."""
    other = Organization.objects.create(name="Other poll 1830", slug="other-poll-1830", owner=nonmember_user)
    foreign = Event.objects.create(
        organization=other, name="Other event", slug="other-event", start=event.start, end=event.end
    )
    poll = _poll(organization, event)
    runner = _Runner()
    pause = _Pause(_locks_the_event)
    runner.start("delete", lambda: delete_event(Event.objects.get(pk=foreign.pk)), pause)
    try:
        assert pause.reached.wait(timeout=10), "the delete never locked the event"
        move = runner.start("move", lambda: _move(poll, foreign.pk))
        move.join(timeout=5)
        assert not move.is_alive(), "the move waits for the lock on the foreign event"
    finally:
        pause.release.set()
        runner.join()

    assert isinstance(runner.outcome["move"][1], PollValidationError), runner.outcome["move"]
    assert runner.outcome["delete"][0] == "ok", runner.outcome["delete"]


@pytest.mark.django_db
def test_a_move_answers_409_when_another_request_moved_the_poll_first(organization: Organization, event: Event) -> None:
    """The lock is on the event read before the poll lock, so another event under the lock is a conflict."""
    poll = _poll(organization, None)
    real = poll_service._lock_events_of_move

    def lock_then_move(*args: t.Any) -> t.Any:
        locked = real(*args)
        Poll.objects.filter(pk=poll.pk).update(event=event)
        return locked

    with (
        patch.object(poll_service, "_lock_events_of_move", side_effect=lock_then_move),
        pytest.raises(HttpError) as error,
    ):
        _move(poll, None)

    assert error.value.status_code == 409
