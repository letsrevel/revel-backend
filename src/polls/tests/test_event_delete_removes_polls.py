"""Deleting an event removes its polls, questionnaires and votes (#1816)."""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventSeries
from events.models.organization import Organization
from events.service.event_series_service import delete_event_series
from events.service.event_update_service import delete_event
from polls.models import Poll
from questionnaires.models import (
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSubmission,
)

pytestmark = pytest.mark.django_db


def _poll_with_vote(organization: Organization, event: Event | None, user: RevelUser, status: Poll.PollStatus) -> Poll:
    q = Questionnaire.objects.create(name=f"poll-{status}")
    mcq = MultipleChoiceQuestion.objects.create(questionnaire=q, question="pick")
    MultipleChoiceOption.objects.create(question=mcq, option="a")
    poll = Poll.objects.create(
        organization=organization,
        event=event,
        questionnaire=q,
        vote_visibility="public",
        status=status,
        opened_at=None if status == Poll.PollStatus.DRAFT else timezone.now(),
    )
    QuestionnaireSubmission.objects.create(user=user, questionnaire=q)
    return poll


def _assert_gone(poll: Poll) -> None:
    qid = poll.questionnaire_id
    assert not Poll.objects.filter(pk=poll.pk).exists()
    assert not Questionnaire.objects.filter(pk=qid).exists()
    assert not MultipleChoiceQuestion.objects.filter(questionnaire_id=qid).exists()
    assert not MultipleChoiceOption.objects.filter(question__questionnaire_id=qid).exists()
    assert not QuestionnaireSubmission.objects.filter(questionnaire_id=qid).exists()


@pytest.mark.parametrize("status", [Poll.PollStatus.OPEN, Poll.PollStatus.DRAFT])
def test_event_delete_removes_poll_questionnaire_and_votes(
    organization: Organization, event: Event, revel_user_factory: t.Any, status: Poll.PollStatus
) -> None:
    poll = _poll_with_vote(organization, event, revel_user_factory(), status)

    delete_event(event)

    assert not Event.objects.filter(pk=event.pk).exists()
    _assert_gone(poll)


def test_series_delete_removes_polls_of_all_events(organization: Organization, revel_user_factory: t.Any) -> None:
    series = EventSeries.objects.create(organization=organization, name="S", slug="s")
    user = revel_user_factory()
    polls = []
    for i in range(2):
        start = timezone.now() + timedelta(days=7 + i)
        ev = Event.objects.create(
            organization=organization,
            event_series=series,
            name=f"E{i}",
            slug=f"e{i}",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            status="open",
            start=start,
            end=start + timedelta(hours=2),
        )
        polls.append(_poll_with_vote(organization, ev, user, Poll.PollStatus.OPEN))

    delete_event_series(series)

    assert not EventSeries.objects.filter(pk=series.pk).exists()
    for poll in polls:
        _assert_gone(poll)


def test_other_polls_untouched(organization: Organization, event: Event, revel_user_factory: t.Any) -> None:
    user = revel_user_factory()
    start = timezone.now() + timedelta(days=9)
    other_event = Event.objects.create(
        organization=organization,
        name="Other",
        slug="other",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status="open",
        start=start,
        end=start + timedelta(hours=2),
    )
    org_poll = _poll_with_vote(organization, None, user, Poll.PollStatus.OPEN)
    other_poll = _poll_with_vote(organization, other_event, user, Poll.PollStatus.OPEN)
    own_poll = _poll_with_vote(organization, event, user, Poll.PollStatus.OPEN)

    delete_event(event)

    _assert_gone(own_poll)
    for kept in (org_poll, other_poll):
        assert Poll.objects.filter(pk=kept.pk).exists()
        assert Questionnaire.objects.filter(pk=kept.questionnaire_id).exists()
        assert QuestionnaireSubmission.objects.filter(questionnaire_id=kept.questionnaire_id).count() == 1
