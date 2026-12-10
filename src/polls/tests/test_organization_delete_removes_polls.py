"""Deleting an organization removes its organization-level polls, questionnaires and votes (#1820)."""

import typing as t

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event
from events.models.organization import Organization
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
def test_org_delete_removes_org_poll_questionnaire_and_votes(
    organization: Organization, revel_user_factory: t.Any, status: Poll.PollStatus
) -> None:
    poll = _poll_with_vote(organization, None, revel_user_factory(), status)

    organization.delete()

    assert not Organization.objects.filter(pk=poll.organization_id).exists()
    _assert_gone(poll)


def test_org_delete_leaves_other_organizations_polls(organization: Organization, revel_user_factory: t.Any) -> None:
    other_org = Organization.objects.create(name="Other Org", slug="other-org", owner=revel_user_factory())
    user = revel_user_factory()
    own_poll = _poll_with_vote(organization, None, user, Poll.PollStatus.OPEN)
    other_poll = _poll_with_vote(other_org, None, user, Poll.PollStatus.OPEN)

    organization.delete()

    _assert_gone(own_poll)
    assert Organization.objects.filter(pk=other_org.pk).exists()
    assert Poll.objects.filter(pk=other_poll.pk).exists()
    assert Questionnaire.objects.filter(pk=other_poll.questionnaire_id).exists()
    assert QuestionnaireSubmission.objects.filter(questionnaire_id=other_poll.questionnaire_id).count() == 1


def test_org_delete_removes_event_poll_of_the_organization(
    organization: Organization, event: Event, revel_user_factory: t.Any
) -> None:
    poll = _poll_with_vote(organization, event, revel_user_factory(), Poll.PollStatus.OPEN)

    organization.delete()

    assert not Event.objects.filter(pk=event.pk).exists()
    _assert_gone(poll)
