"""The click that submits the answers of a guest (#2118)."""

import json
import typing as t
from unittest.mock import patch

import jwt
import pytest
from django.core.cache import cache

from accounts.models import RevelUser
from events.models import Event, EventInvitation, EventQuestionnaireSubmission, EventToken
from events.service.guest_answers_store import load
from events.service.guest_answers_tokens import decode_confirm_token
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

from .conftest import EMAIL, FIRST_NAME, Form, Sent, confirm, make_form

pytestmark = pytest.mark.django_db


def _guest_exists() -> bool:
    return RevelUser.objects.filter(email=EMAIL).exists()


def test_click_submits_and_evaluates(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())

    response = click(sent.token)

    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "no-store"
    assert response.json() == {
        "event_id": str(open_event.pk),
        "event_name": open_event.name,
        "event_slug": open_event.slug,
        "organization_slug": open_event.organization.slug,
        "requires_ticket": False,
        "event_token": None,
        "questionnaires": [{"questionnaire_id": form.id, "name": "Admission", "requires_evaluation": True}],
    }
    user = RevelUser.objects.get(email=EMAIL)
    assert (user.guest, user.first_name, user.language) == (True, FIRST_NAME, "en")
    submission = QuestionnaireSubmission.objects.get(user=user)
    batch = decode_confirm_token(sent.token)[0].batch
    assert (submission.metadata or {})["guest_batch"] == batch
    assert submission.source_event is not None
    assert submission.source_event["event_id"] == str(open_event.pk)
    assert submission.evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
    assert EventQuestionnaireSubmission.objects.get(submission=submission).event_id == open_event.pk
    assert load(batch) is None
    assert "token" not in response.json() and "access" not in response.json()


def test_one_email_confirms_two_questionnaires(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    second = make_form(open_event, "Second", per_event=True)
    sent = send_answers(open_event, form.answers(), second.answers())

    response = click(sent.token)

    assert [q["name"] for q in response.json()["questionnaires"]] == ["Admission", "Second"]
    assert QuestionnaireSubmission.objects.filter(user__email=EMAIL).count() == 2


def test_evaluation_waits_for_the_commit(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())

    with patch("events.service.event_questionnaire_service.evaluate_questionnaire_submission.delay") as delay:
        assert confirm(sent.token).status_code == 200

    delay.assert_not_called()


def test_one_failed_publish_does_not_stop_the_rest(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers(), make_form(open_event, "Second").answers())

    task = "events.service.event_questionnaire_service.evaluate_questionnaire_submission.delay"
    with patch(task, side_effect=[RuntimeError("broker"), None]) as delay:
        response = click(sent.token)

    assert response.status_code == 200, response.content
    assert delay.call_count == 2
    assert load(decode_confirm_token(sent.token)[0].batch) is None


def test_guest_gets_the_language_of_the_request(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_ACCEPT_LANGUAGE="de")

    assert click(sent.token).status_code == 200

    assert RevelUser.objects.get(email=EMAIL).language == "de"


def test_one_refusal_saves_nothing_and_keeps_the_link(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    second = make_form(open_event, "Second", mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL)
    # The order of the submissions is the order of the ids: refuse the later one.
    first_form, refused = sorted([form, second], key=lambda item: item.link.questionnaire_id)
    earlier = send_answers(open_event, refused.answers())
    assert click(earlier.token).status_code == 200
    user = RevelUser.objects.get(email=EMAIL)
    refused.link.questionnaire.evaluation_mode = Questionnaire.QuestionnaireEvaluationMode.MANUAL
    refused.link.questionnaire.save()
    QuestionnaireEvaluation.objects.filter(submission__user=user).update(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW
    )
    sent = send_answers(open_event, first_form.answers(), refused.answers())

    response = click(sent.token)

    assert response.status_code == 400
    assert response.json() == {
        "detail": "You have a submission pending evaluation.",
        "code": "guest_questionnaire_refused",
        "questionnaire_id": refused.id,
        "questionnaire_name": refused.link.questionnaire.name,
        "event_name": open_event.name,
        "event_slug": open_event.slug,
        "organization_slug": open_event.organization.slug,
        "event_token": None,
    }
    assert QuestionnaireSubmission.objects.filter(user=user).count() == 1
    QuestionnaireSubmission.objects.filter(user=user).delete()
    assert click(sent.token).status_code == 200


def test_a_refusal_keeps_no_guest_and_no_link_use(
    open_event: Event, form: Form, organization_owner_user: RevelUser, send_answers: t.Callable[..., Sent]
) -> None:
    token = EventToken.objects.create(event=open_event, issuer=organization_owner_user, invitation_payload={})
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=token.pk)
    form.question.delete()

    response = confirm(sent.token)

    assert response.status_code == 400
    assert response.json()["code"] == "guest_questionnaire_refused"
    assert response.json()["detail"] == "You submitted answers refer to a different questionnaire."
    assert response.json()["questionnaire_name"] == "Admission"
    assert not _guest_exists()
    assert not EventInvitation.objects.exists()
    token.refresh_from_db()
    assert token.uses == 0


def test_second_click_says_expired(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200

    response = click(sent.token)

    assert response.json()["code"] == "guest_questionnaires_expired"
    assert QuestionnaireSubmission.objects.count() == 1


def test_a_used_token_is_refused_when_the_answers_are_still_there(
    open_event: Event, send_answers: t.Callable[..., Sent]
) -> None:
    form = make_form(open_event, mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL)
    sent = send_answers(open_event, form.answers())
    # No callbacks run here, so the waiting answers stay.
    assert confirm(sent.token).status_code == 200
    QuestionnaireSubmission.objects.all().delete()

    response = confirm(sent.token)

    assert response.status_code == 401
    assert not QuestionnaireSubmission.objects.exists()


def test_token_submits_only_its_own_answers(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    send_answers(open_event, form.answers(), email="other@example.com")
    sent = send_answers(open_event, form.answers())

    assert click(sent.token).status_code == 200

    assert [s.user.email for s in QuestionnaireSubmission.objects.all()] == [EMAIL]


def test_address_that_became_an_account(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    RevelUser.objects.create_user(username=EMAIL, email=EMAIL, password="pass")

    response = click(sent.token)

    assert response.json()["code"] == "guest_account_exists"
    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.parametrize("per_event", [True, False])
def test_an_approval_of_another_event(
    per_event: bool,
    open_event: Event,
    event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
) -> None:
    form = make_form(open_event, per_event=per_event)
    Event.objects.filter(pk=event.pk).update(
        accept_guest_questionnaires=True, can_attend_without_login=True, start=open_event.start, end=open_event.end
    )
    form.link.events.add(event)
    assert click(send_answers(open_event, form.answers()).token).status_code == 200

    response = click(send_answers(event, form.answers()).token)

    assert response.status_code == (200 if per_event else 400), response.content
    assert QuestionnaireSubmission.objects.count() == (2 if per_event else 1)


def test_the_address_is_in_no_token_and_no_key(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers())
    batch = decode_confirm_token(sent.token)[0].batch

    # The segments of a JWT are base64, so look at the claims, also at those that the schema drops.
    assert EMAIL not in json.dumps(jwt.decode(sent.token, options={"verify_signature": False}))
    assert cache.get(f"guest-answers:{batch}") is not None
    assert EMAIL not in batch
