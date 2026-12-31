"""The request that takes the answers of a guest and sends the confirmation email (#2118)."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import GlobalBan, RevelUser
from events.models import Event, EventToken
from events.tasks import send_guest_questionnaire_confirmation
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextQuestion,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSubmission,
)

from .conftest import EMAIL, Form, Sent, make_form, post_request, request_url

pytestmark = pytest.mark.django_db

MESSAGE = {"message": "Please check your email to confirm your answers"}


def _nothing_saved() -> bool:
    return not RevelUser.objects.filter(email__iexact=EMAIL).exists() and not QuestionnaireSubmission.objects.exists()


def _post(event: Event, form: Form, capture: t.Any, email: str = EMAIL, **headers: t.Any) -> tuple[t.Any, MagicMock]:
    with patch.object(send_guest_questionnaire_confirmation, "delay") as delay:
        with capture(execute=True):
            response = post_request(event, [form.answers()], email, **headers)
    return response, delay


def test_request_writes_nothing_and_sends_one_email(
    open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    response, delay = _post(open_event, form, django_capture_on_commit_callbacks, email="Guest@Example.com")

    assert response.status_code == 200
    assert response.json() == MESSAGE
    delay.assert_called_once()
    email, _token, _delete_token, event_id, language = delay.call_args.args
    assert (email, event_id, language) == (EMAIL, str(open_event.pk), "en")
    assert _nothing_saved()


@pytest.mark.parametrize("state", ["guest", "answered", "approved"])
def test_every_guest_state_gets_the_same_response(
    state: str,
    open_event: Event,
    form: Form,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    unknown, _ = _post(open_event, form, django_capture_on_commit_callbacks, email="unknown@example.com")
    if state == "guest":
        RevelUser.objects.create(username=EMAIL, email=EMAIL, guest=True)
    else:
        if state == "answered":
            form.link.questionnaire.evaluation_mode = Questionnaire.QuestionnaireEvaluationMode.MANUAL
            form.link.questionnaire.save()
        assert click(send_answers(open_event, form.answers()).token).status_code == 200

    response, delay = _post(open_event, form, django_capture_on_commit_callbacks)

    assert (response.status_code, response.content) == (unknown.status_code, unknown.content)
    delay.assert_called_once()


def test_known_and_unknown_address_run_the_same_queries(
    open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    RevelUser.objects.create(username=EMAIL, email=EMAIL, guest=True)
    _post(open_event, form, django_capture_on_commit_callbacks, email="warmup@example.com")

    counts = []
    for email in ("unknown@example.com", EMAIL):
        with CaptureQueriesContext(connection) as queries:
            _post(open_event, form, django_capture_on_commit_callbacks, email=email)
        counts.append(len(queries))

    assert counts[0] == counts[1]


def test_fourth_email_is_not_sent_and_stores_nothing(
    open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    for _ in range(3):
        _, delay = _post(open_event, form, django_capture_on_commit_callbacks)
        delay.assert_called_once()

    with patch("events.service.guest_answers_store.store") as store:
        response, delay = _post(open_event, form, django_capture_on_commit_callbacks)

    assert (response.status_code, response.json()) == (200, MESSAGE)
    delay.assert_not_called()
    store.assert_not_called()


def test_full_account_gets_its_code(
    open_event: Event, form: Form, member_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    response, delay = _post(open_event, form, django_capture_on_commit_callbacks, email=member_user.email)

    assert response.status_code == 400
    assert response.json()["code"] == "guest_account_exists"
    delay.assert_not_called()


@pytest.mark.parametrize("reason", ["banned", "inactive"])
def test_refused_address_gets_403(
    reason: str, open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    if reason == "banned":
        GlobalBan.objects.create(ban_type=GlobalBan.BanType.EMAIL, value=EMAIL)
    else:
        RevelUser.objects.create(username=EMAIL, email=EMAIL, guest=True, is_active=False)

    response, delay = _post(open_event, form, django_capture_on_commit_callbacks)

    assert response.status_code == 403
    delay.assert_not_called()


def test_signed_in_user_is_refused(open_event: Event, form: Form, member_client: t.Any) -> None:
    body = {"email": EMAIL, "submissions": [form.answers()]}

    response = member_client.post(request_url(open_event), data=body, content_type="application/json")

    assert response.status_code == 400


def test_bot_protection_is_checked(open_event: Event, form: Form, settings: t.Any) -> None:
    settings.TURNSTILE_SITE_KEY = "site-key"
    settings.TURNSTILE_SECRET_KEY = "secret-key"

    response = post_request(open_event, [form.answers()])

    assert response.status_code == 400
    assert response.json() == {"detail": "Bot verification failed. Please try again."}


@pytest.mark.parametrize("field", ["can_attend_without_login", "accept_guest_questionnaires"])
def test_closed_when_a_switch_is_off(field: str, open_event: Event, form: Form) -> None:
    Event.objects.filter(pk=open_event.pk).update(**{field: False})

    response = post_request(open_event, [form.answers()])

    assert response.status_code == 400
    assert response.json()["code"] == "guest_questionnaires_closed"
    assert response.json()["event_name"] is None


def test_closed_when_a_questionnaire_asks_for_a_file(open_event: Event, form: Form) -> None:
    FileUploadQuestion.objects.create(questionnaire=make_form(open_event, "Files").link.questionnaire, question="CV")

    response = post_request(open_event, [form.answers()])

    assert response.json()["code"] == "guest_questionnaires_closed"


def _past_deadline(event: Event) -> None:
    Event.objects.filter(pk=event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))


def test_closed_after_the_deadline(open_event: Event, form: Form) -> None:
    _past_deadline(open_event)

    response = post_request(open_event, [form.answers()])

    assert response.json()["code"] == "guest_questionnaires_deadline_passed"


def test_invitation_link_waives_the_deadline(
    open_event: Event,
    form: Form,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
    client: t.Any,
) -> None:
    _past_deadline(open_event)
    token = EventToken.objects.create(
        event=open_event, issuer=organization_owner_user, invitation_payload={"waives_apply_deadline": True}
    )
    headers = {"HTTP_X_EVENT_TOKEN": token.pk}
    listing = reverse("api:list_guest_questionnaires", kwargs={"event_id": open_event.pk})

    assert client.get(listing).json()["open"] is False
    assert client.get(listing, **headers).json()["open"] is True
    response, delay = _post(open_event, form, django_capture_on_commit_callbacks, **headers)

    assert response.status_code == 200, response.content
    delay.assert_called_once()


def test_questionnaire_of_another_event_is_refused(open_event: Event, form: Form, event: Event) -> None:
    other = make_form(event, "Other")

    response = post_request(open_event, [form.answers(), other.answers()])

    assert response.status_code == 400
    body = response.json()
    assert (body["code"], body["questionnaire_id"]) == ("guest_questionnaire_refused", other.id)
    assert body["questionnaire_name"] is None


def test_missing_mandatory_answer_is_refused(open_event: Event, form: Form) -> None:
    response = post_request(open_event, [{"questionnaire_id": form.id}])

    assert response.status_code == 400
    assert response.json() == {"detail": "You are missing mandatory answers."}


def test_one_option_sent_twice_is_refused(open_event: Event, form: Form) -> None:
    answers = form.answers()
    answers["multiple_choice_answers"][0]["options_id"] *= 2

    response = post_request(open_event, [answers])

    assert response.status_code == 422
    assert "only once" in response.content.decode()


@pytest.mark.parametrize("link", ["no_waiver", "other_event"])
def test_other_invitation_links_do_not_waive_the_deadline(
    open_event: Event, form: Form, event: Event, organization_owner_user: RevelUser, client: t.Any, link: str
) -> None:
    _past_deadline(open_event)
    target, payload = (open_event, {}) if link == "no_waiver" else (event, {"waives_apply_deadline": True})
    token = EventToken.objects.create(event=target, issuer=organization_owner_user, invitation_payload=payload)
    headers = {"HTTP_X_EVENT_TOKEN": token.pk}
    listing = reverse("api:list_guest_questionnaires", kwargs={"event_id": open_event.pk})

    assert client.get(listing, **headers).json()["open"] is False
    response = post_request(open_event, [form.answers()], **headers)
    assert response.json()["code"] == "guest_questionnaires_deadline_passed"


def test_closed_for_an_event_that_needs_a_full_profile(open_event: Event, form: Form, client: t.Any) -> None:
    Event.objects.filter(pk=open_event.pk).update(requires_full_profile=True)

    listing = client.get(reverse("api:list_guest_questionnaires", kwargs={"event_id": open_event.pk}))
    assert listing.json() == {"open": False, "questionnaires": []}
    assert post_request(open_event, [form.answers()]).json()["code"] == "guest_questionnaires_closed"


def test_a_nul_in_a_free_text_answer_is_refused_at_the_request(
    open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    """PostgreSQL cannot store it, so the click would fail after the guest got the email."""
    question = FreeTextQuestion.objects.create(questionnaire=form.link.questionnaire, question="Why?")
    answers = {**form.answers(), "free_text_answers": [{"question_id": str(question.pk), "answer": "a\x00b"}]}

    with patch.object(send_guest_questionnaire_confirmation, "delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            response = post_request(open_event, [answers])

    assert response.status_code == 422, response.content
    delay.assert_not_called()


@pytest.mark.parametrize("sent_as", ["free_text_answers", "multiple_choice_answers"])
def test_a_question_in_the_wrong_answer_list_is_refused_at_the_request(
    sent_as: str, open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    text = FreeTextQuestion.objects.create(questionnaire=form.link.questionnaire, question="Why?")
    answers = form.answers()
    if sent_as == "free_text_answers":
        MultipleChoiceQuestion.objects.filter(pk=form.question.pk).update(is_mandatory=False)
        answers["multiple_choice_answers"] = []
        answers[sent_as] = [{"question_id": str(form.question.pk), "answer": "yes"}]
    else:
        answers[sent_as].append({"question_id": str(text.pk), "options_id": []})

    with patch.object(send_guest_questionnaire_confirmation, "delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            response = post_request(open_event, [answers])

    assert response.status_code == 400, response.content
    delay.assert_not_called()


def test_a_question_in_the_wrong_answer_list_is_refused_for_an_account(
    open_event: Event, form: Form, nonmember_client: Client
) -> None:
    MultipleChoiceQuestion.objects.filter(pk=form.question.pk).update(is_mandatory=False)
    url = reverse(
        "api:submit_questionnaire", kwargs={"event_id": open_event.pk, "questionnaire_id": form.link.questionnaire_id}
    )
    body = {
        "questionnaire_id": form.id,
        "status": "ready",
        "free_text_answers": [{"question_id": str(form.question.pk), "answer": "yes"}],
    }

    response = nonmember_client.post(url, data=body, content_type="application/json")

    assert response.status_code == 400, response.content
    assert not QuestionnaireSubmission.objects.exists()
