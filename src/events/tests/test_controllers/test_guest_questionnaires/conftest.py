"""Fixtures for the questionnaire answers of guests (#2118)."""

import typing as t
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event, OrganizationQuestionnaire
from events.tasks import send_guest_questionnaire_confirmation
from questionnaires.models import MultipleChoiceOption, MultipleChoiceQuestion, Questionnaire

# The accents keep them out of every random token.
FIRST_NAME, LAST_NAME = "Sämi", "Döe"
EMAIL = "guest@example.com"


@dataclass
class Form:
    """One admission questionnaire with a single mandatory question."""

    link: OrganizationQuestionnaire
    question: MultipleChoiceQuestion
    yes: MultipleChoiceOption
    no: MultipleChoiceOption

    @property
    def id(self) -> str:
        return str(self.link.questionnaire_id)

    def answers(self, *, correct: bool = True) -> dict[str, t.Any]:
        option = self.yes if correct else self.no
        return {
            "questionnaire_id": self.id,
            "multiple_choice_answers": [{"question_id": str(self.question.pk), "options_id": [str(option.pk)]}],
        }


@dataclass
class Sent:
    """One accepted request and the tokens of its email."""

    response: t.Any
    token: str
    delete_token: str


def make_form(
    event: Event,
    name: str = "Admission",
    *,
    mode: str = Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC,
    per_event: bool = False,
    requires_evaluation: bool = True,
    **questionnaire_fields: t.Any,
) -> Form:
    questionnaire = Questionnaire.objects.create(
        name=name,
        status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        evaluation_mode=mode,
        min_score=50,
        **questionnaire_fields,
    )
    link = OrganizationQuestionnaire.objects.create(
        organization=event.organization,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        per_event=per_event,
        requires_evaluation=requires_evaluation,
    )
    link.events.add(event)
    question = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="Ok?", is_mandatory=True)
    yes = MultipleChoiceOption.objects.create(question=question, option="yes", is_correct=True)
    no = MultipleChoiceOption.objects.create(question=question, option="no")
    return Form(link, question, yes, no)


def request_url(event: Event) -> str:
    return reverse("api:submit_guest_questionnaires", kwargs={"event_id": event.pk})


def post_request(event: Event, submissions: list[dict[str, t.Any]], email: str = EMAIL, **headers: t.Any) -> t.Any:
    body = {"email": email, "first_name": FIRST_NAME, "last_name": LAST_NAME, "submissions": submissions}
    return Client().post(request_url(event), data=body, content_type="application/json", **headers)


def confirm(token: str) -> t.Any:
    return Client().post(
        reverse("api:confirm_guest_questionnaires"), data={"token": token}, content_type="application/json"
    )


def answers_page(token: str) -> t.Any:
    return Client().get(reverse("api:get_guest_answers"), {"token": token})


def delete_answers(token: str) -> t.Any:
    return Client().delete(f"{reverse('api:delete_guest_answers')}?token={token}")


@pytest.fixture
def open_event(public_event: Event) -> Event:
    public_event.can_attend_without_login = True
    public_event.accept_guest_questionnaires = True
    public_event.requires_ticket = False
    public_event.save(update_fields=["can_attend_without_login", "accept_guest_questionnaires", "requires_ticket"])
    return public_event


@pytest.fixture
def form(open_event: Event) -> Form:
    return make_form(open_event)


@pytest.fixture
def send_answers(django_capture_on_commit_callbacks: t.Any) -> t.Callable[..., Sent]:
    """Send a request that is accepted and give the tokens that the email would carry."""

    def send(event: Event, *submissions: dict[str, t.Any], email: str = EMAIL, **headers: t.Any) -> Sent:
        with patch.object(send_guest_questionnaire_confirmation, "delay") as delay:
            with django_capture_on_commit_callbacks(execute=True):
                response = post_request(event, list(submissions), email, **headers)
        assert response.status_code == 200, response.content
        _email, token, delete_token, _event_id, _language = delay.call_args.args
        return Sent(response, token, delete_token)

    return send


@pytest.fixture
def click(django_capture_on_commit_callbacks: t.Any) -> t.Callable[[str], t.Any]:
    """Confirm a token and run what waits for the commit, the evaluation too."""

    def run(token: str) -> t.Any:
        with django_capture_on_commit_callbacks(execute=True):
            return confirm(token)

    return run
