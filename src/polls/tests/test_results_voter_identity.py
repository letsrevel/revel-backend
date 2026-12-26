"""Which parts of a voter's identity each viewer gets, on the results route and on the poll detail."""

import typing as t

import pytest
from django.test.client import Client
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember
from events.models.mixins import ResourceVisibility
from polls.models import Poll
from questionnaires.models import (
    FreeTextAnswer,
    FreeTextQuestion,
    MultipleChoiceAnswer,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSubmission,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def member_client(organization: Organization, revel_user_factory: t.Any) -> Client:
    """Client for a member of the organization who did not vote."""
    member: RevelUser = revel_user_factory()
    OrganizationMember.objects.create(organization=organization, user=member)
    refresh = RefreshToken.for_user(member)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


def _named_poll(organization: Organization, voter: RevelUser) -> Poll:
    """A closed poll with one MC and one free-text answer of ``voter``, not anonymous for anybody signed in."""
    questionnaire = Questionnaire.objects.create(name="Q")
    question = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="Eggs")
    option = MultipleChoiceOption.objects.create(question=question, option="yes")
    text_question = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="Why")
    poll = Poll.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        vote_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_visibility=ResourceVisibility.MEMBERS_ONLY,
        result_timing=Poll.PollResultTiming.AFTER_CLOSE,
        status=Poll.PollStatus.CLOSED,
        closed_at=timezone.now(),
        staff_anonymous=False,
        public_anonymous=False,
    )
    submission = QuestionnaireSubmission.objects.create(
        user=voter,
        questionnaire=questionnaire,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now(),
    )
    MultipleChoiceAnswer.objects.create(submission=submission, question=question, option=option)
    FreeTextAnswer.objects.create(submission=submission, question=text_question, answer="because")
    return poll


def _voter_entries(client: Client, poll: Poll) -> list[tuple[str | None, str | None, str | None]]:
    """``(id, name, email)`` from the MC voter and the free-text row, on the results route and the detail."""
    results = client.get(f"/api/polls/{poll.id}/results")
    detail = client.get(f"/api/polls/{poll.id}/")
    assert results.status_code == detail.status_code == 200, (results.content, detail.content)
    entries = []
    for body in (results.json(), detail.json()["results"]):
        [voter] = body["mc_question_stats"][0]["options"][0]["voters"]
        [text_row] = body["free_text_responses"]
        entries += [(row["user_id"], row["user_display_name"], row["user_email"]) for row in (voter, text_row)]
    return entries


@pytest.mark.parametrize("name", ["Bob Voter", "@robin", "DJ @ Night"])
def test_member_gets_name_without_email(
    member_client: Client, organization: Organization, revel_user_factory: t.Any, name: str
) -> None:
    voter = revel_user_factory(preferred_name=name)
    poll = _named_poll(organization, voter)
    assert _voter_entries(member_client, poll) == [(str(voter.id), name, None)] * 4


@pytest.mark.parametrize("preferred_name", ["", "NoName@Example.com"])
def test_member_gets_null_name_for_voter_without_real_name(
    member_client: Client, organization: Organization, revel_user_factory: t.Any, preferred_name: str
) -> None:
    voter = revel_user_factory(
        username="noname@example.com",
        email="noname@example.com",
        first_name="",
        last_name="",
        preferred_name=preferred_name,
    )
    poll = _named_poll(organization, voter)
    assert _voter_entries(member_client, poll) == [(str(voter.id), None, None)] * 4


@pytest.mark.parametrize("client_fixture", ["owner_client", "staff_client"])
@pytest.mark.parametrize("name", ["Bob Voter", ""])
def test_staff_get_name_and_email(
    request: pytest.FixtureRequest,
    organization: Organization,
    revel_user_factory: t.Any,
    client_fixture: str,
    name: str,
) -> None:
    voter = revel_user_factory(first_name="", last_name="", preferred_name=name)
    poll = _named_poll(organization, voter)
    expected = (str(voter.id), name or voter.username, voter.email)
    assert _voter_entries(request.getfixturevalue(client_fixture), poll) == [expected] * 4


@pytest.mark.parametrize("client_fixture", ["authenticated_client", "anonymous_client"])
def test_outsiders_get_no_results(
    request: pytest.FixtureRequest, organization: Organization, revel_user_factory: t.Any, client_fixture: str
) -> None:
    poll = _named_poll(organization, revel_user_factory())
    client: Client = request.getfixturevalue(client_fixture)
    assert client.get(f"/api/polls/{poll.id}/results").status_code in (403, 404)
