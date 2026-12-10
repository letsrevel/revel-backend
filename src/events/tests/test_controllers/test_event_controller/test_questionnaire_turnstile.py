"""Turnstile on the questionnaire answer routes (#1822)."""

import typing as t
from unittest.mock import MagicMock, patch

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.exceptions import TurnstileFailedError
from common.authentication import I18nJWTAuth
from events.models import Event
from mcp_server.dispatch import path_view_for
from questionnaires.models import Questionnaire, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

VERIFY = "accounts.service.turnstile.verify_turnstile"
EVAL_TASK = "events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay"
BOT_MESSAGE = "Bot verification failed. Please try again."


@pytest.fixture
def turnstile_on(settings: t.Any) -> t.Any:
    settings.TURNSTILE_SITE_KEY = "site-key"
    settings.TURNSTILE_SECRET_KEY = "secret-key"
    return settings


def _url(event: Event, questionnaire: Questionnaire) -> str:
    return reverse("api:submit_questionnaire", kwargs={"event_id": event.pk, "questionnaire_id": questionnaire.pk})


def _body(questionnaire: Questionnaire, status: str = "ready", **extra: t.Any) -> bytes:
    mcq = questionnaire.multiplechoicequestion_questions.first()
    assert mcq is not None
    option = mcq.options.first()
    assert option is not None
    body = {
        "questionnaire_id": str(questionnaire.pk),
        "status": status,
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],
        **extra,
    }
    return orjson.dumps(body)


@patch(EVAL_TASK)
def test_missing_token_rejected_and_nothing_written(
    mock_eval: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    response = nonmember_client.post(
        _url(public_event, event_questionnaire), data=_body(event_questionnaire), content_type="application/json"
    )
    assert response.status_code == 400
    assert response.json() == {"detail": BOT_MESSAGE}
    assert QuestionnaireSubmission.objects.count() == 0
    mock_eval.assert_not_called()


@patch(VERIFY, side_effect=TurnstileFailedError(BOT_MESSAGE))
def test_rejected_token_returns_400_and_nothing_written(
    mock_verify: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    response = nonmember_client.post(
        _url(public_event, event_questionnaire),
        data=_body(event_questionnaire, turnstile_token="bad"),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json() == {"detail": BOT_MESSAGE}
    mock_verify.assert_called_once()
    assert QuestionnaireSubmission.objects.count() == 0


@patch(VERIFY)
def test_good_token_submits(
    mock_verify: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    response = nonmember_client.post(
        _url(public_event, event_questionnaire),
        data=_body(event_questionnaire, turnstile_token="tok"),
        content_type="application/json",
        REMOTE_ADDR="9.9.9.9",
    )
    assert response.status_code == 200, response.content
    mock_verify.assert_called_once_with("tok", "9.9.9.9")
    assert QuestionnaireSubmission.objects.count() == 1


def test_no_token_needed_when_turnstile_is_off(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire, settings: t.Any
) -> None:
    settings.TURNSTILE_SITE_KEY = ""
    settings.TURNSTILE_SECRET_KEY = ""
    response = nonmember_client.post(
        _url(public_event, event_questionnaire), data=_body(event_questionnaire), content_type="application/json"
    )
    assert response.status_code == 200, response.content


def test_draft_save_needs_no_token(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire, turnstile_on: t.Any
) -> None:
    response = nonmember_client.post(
        _url(public_event, event_questionnaire),
        data=_body(event_questionnaire, status="draft"),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


@pytest.mark.parametrize("url_name", ["submit_questionnaire", "submit_membership_questionnaire"])
def test_answer_routes_are_session_only(url_name: str) -> None:
    """Pin the auth class: ``ScopedJWTAuth`` or ``OptionalAuth`` would let app tokens or anonymous callers answer."""
    op = next(o for o in path_view_for(url_name).operations if "POST" in o.methods)
    assert [type(a) for a in op.auth_callbacks] == [I18nJWTAuth]


def test_draft_cannot_become_ready_without_a_token(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire, turnstile_on: t.Any
) -> None:
    """A tokenless draft is saved, but finalizing it without a token is refused and the draft stays a draft."""
    url = _url(public_event, event_questionnaire)
    draft = nonmember_client.post(url, data=_body(event_questionnaire, status="draft"), content_type="application/json")
    assert draft.status_code == 200, draft.content

    ready = nonmember_client.post(url, data=_body(event_questionnaire), content_type="application/json")

    assert ready.status_code == 400
    assert ready.json() == {"detail": BOT_MESSAGE}
    statuses = list(QuestionnaireSubmission.objects.values_list("status", flat=True))
    assert statuses == [QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT]
