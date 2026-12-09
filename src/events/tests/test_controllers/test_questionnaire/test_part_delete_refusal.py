"""Deleting a questionnaire part is refused once the questionnaire has submitted (READY) answers (#1762)."""

import typing as t

import pytest
from django.test import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationQuestionnaire
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextAnswer,
    FreeTextQuestion,
    MultipleChoiceAnswer,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSection,
    QuestionnaireSubmission,
)

pytestmark = pytest.mark.django_db

Status = QuestionnaireSubmission.QuestionnaireSubmissionStatus

# route name -> (url kwarg name, model, how to build the part)
ROUTES = ["delete_section", "delete_mc_question", "delete_mc_option", "delete_ft_question", "delete_fu_question"]


class _Setup(t.NamedTuple):
    org_questionnaire: OrganizationQuestionnaire
    questionnaire: Questionnaire
    parts: dict[str, t.Any]
    submission_user: RevelUser


@pytest.fixture
def setup(organization: Organization, member_user: RevelUser) -> _Setup:
    questionnaire = Questionnaire.objects.create(name="Q")
    org_questionnaire = OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=questionnaire)
    section = QuestionnaireSection.objects.create(questionnaire=questionnaire, name="S", order=1)
    mc = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="mc?", order=1)
    option = MultipleChoiceOption.objects.create(question=mc, option="yes", order=1)
    ft = FreeTextQuestion.objects.create(questionnaire=questionnaire, question="ft?", order=2)
    fu = FileUploadQuestion.objects.create(questionnaire=questionnaire, question="fu?", order=3)
    parts = {
        "delete_section": (section, {"section_id": section.id}),
        "delete_mc_question": (mc, {"question_id": mc.id}),
        "delete_mc_option": (option, {"option_id": option.id}),
        "delete_ft_question": (ft, {"question_id": ft.id}),
        "delete_fu_question": (fu, {"question_id": fu.id}),
    }
    return _Setup(org_questionnaire, questionnaire, parts, member_user)


def _submit(s: _Setup, status: str) -> QuestionnaireSubmission:
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=s.questionnaire, user=s.submission_user, status=status
    )
    mc = s.parts["delete_mc_question"][0]
    option = s.parts["delete_mc_option"][0]
    ft = s.parts["delete_ft_question"][0]
    MultipleChoiceAnswer.objects.create(submission=submission, question=mc, option=option)
    FreeTextAnswer.objects.create(submission=submission, question=ft, answer="hello")
    return submission


def _delete(client: Client, s: _Setup, route: str) -> t.Any:
    kwargs = {"org_questionnaire_id": s.org_questionnaire.id, **s.parts[route][1]}
    return client.delete(reverse(f"api:{route}", kwargs=kwargs))


@pytest.mark.parametrize("route", ROUTES)
def test_delete_refused_with_ready_submission(organization_owner_client: Client, setup: _Setup, route: str) -> None:
    """A READY submission blocks the delete with a 409; the part and the answers stay."""
    _submit(setup, Status.READY)
    part = setup.parts[route][0]

    response = _delete(organization_owner_client, setup, route)

    assert response.status_code == 409
    assert "submitted answers" in response.json()["detail"]
    assert type(part).objects.filter(pk=part.pk).exists()
    assert MultipleChoiceAnswer.objects.count() == 1
    assert FreeTextAnswer.objects.count() == 1


@pytest.mark.parametrize("route", ROUTES)
def test_delete_allowed_with_only_draft_submission(
    organization_owner_client: Client, setup: _Setup, route: str
) -> None:
    """A DRAFT submission does not block the delete."""
    _submit(setup, Status.DRAFT)
    part = setup.parts[route][0]

    response = _delete(organization_owner_client, setup, route)

    assert response.status_code == 204
    assert not type(part).objects.filter(pk=part.pk).exists()


@pytest.mark.parametrize("route", ROUTES)
def test_delete_allowed_without_submissions(organization_owner_client: Client, setup: _Setup, route: str) -> None:
    """With no submissions the delete works."""
    part = setup.parts[route][0]

    response = _delete(organization_owner_client, setup, route)

    assert response.status_code == 204
    assert not type(part).objects.filter(pk=part.pk).exists()
