"""Tests for /events/{event_id}/questionnaire/{questionnaire_id} endpoints."""

import json
import typing as t
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitation,
    EventQuestionnaireSubmission,
    OrganizationQuestionnaire,
)
from events.service import tokens as token_service
from questionnaires.models import (
    Questionnaire,
    QuestionnaireSubmission,
)

pytestmark = pytest.mark.django_db


def test_get_questionnaire_success(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire
) -> None:
    """Test successfully retrieving a questionnaire for a visible event."""
    url = reverse(
        "api:get_questionnaire", kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk}
    )
    response = nonmember_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(event_questionnaire.pk)
    assert len(data["multiple_choice_questions"]) == 1
    assert len(data["free_text_questions"]) == 1


def test_get_questionnaire_for_invisible_event_fails(
    nonmember_client: Client, private_event: Event, event_questionnaire: Questionnaire
) -> None:
    """Test that trying to get a questionnaire for an event the user can't see returns 404."""
    # Link the questionnaire to the private event instead
    OrganizationQuestionnaire.objects.filter(questionnaire=event_questionnaire).delete()
    org_q = OrganizationQuestionnaire.objects.create(
        organization=private_event.organization, questionnaire=event_questionnaire
    )
    org_q.events.add(private_event)

    url = reverse(
        "api:get_questionnaire", kwargs={"event_id": private_event.pk, "questionnaire_id": event_questionnaire.pk}
    )
    response = nonmember_client.get(url)
    assert response.status_code == 404


def test_get_nonexistent_questionnaire_fails(nonmember_client: Client, public_event: Event) -> None:
    """Test that getting a non-existent questionnaire ID returns 404."""
    url = reverse("api:get_questionnaire", kwargs={"event_id": public_event.pk, "questionnaire_id": uuid.uuid4()})
    response = nonmember_client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db(transaction=True)
@patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay")
def test_submit_questionnaire_success_no_auto_eval(
    mock_evaluate_task: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
) -> None:
    """Test a successful submission that does not trigger immediate evaluation.

    Uses ``transaction=True`` because ``submit_questionnaire`` schedules
    ``evaluate_questionnaire_submission`` via ``transaction.on_commit``. In
    default pytest-django mode the wrapping transaction is rolled back and the
    callback never fires, breaking the ``mock_evaluate_task`` assertion.
    """
    mcq = event_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert "score" not in data  # It returns a QuestionnaireSubmissionResponseSchema
    assert QuestionnaireSubmission.objects.count() == 1
    submission = QuestionnaireSubmission.objects.first()
    mock_evaluate_task.assert_called_once_with(str(submission.pk))  # type: ignore[union-attr]


@pytest.mark.django_db(transaction=True)
@patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay")
def test_submit_questionnaire_success_with_auto_eval(
    mock_evaluate_task: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    auto_eval_questionnaire: Questionnaire,
) -> None:
    """Test a successful submission that triggers immediate evaluation.

    Uses ``transaction=True`` because ``submit_questionnaire`` schedules
    ``evaluate_questionnaire_submission`` via ``transaction.on_commit``. In
    default pytest-django mode the wrapping transaction is rolled back and the
    callback never fires, breaking the ``mock_evaluate_task`` assertion.
    """
    mcq = auto_eval_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": auto_eval_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(auto_eval_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert "score" not in data
    assert QuestionnaireSubmission.objects.count() == 1
    submission = QuestionnaireSubmission.objects.first()
    mock_evaluate_task.assert_called_once_with(str(submission.pk))  # type: ignore[union-attr]


def test_submit_questionnaire_missing_mandatory_fails(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire
) -> None:
    """Test submitting without a mandatory answer returns 400."""
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    # The questionnaire has one mandatory MCQ, but we submit no answers.
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 400
    assert "You are missing mandatory answers" in response.json()["detail"]


def test_submit_missing_mandatory_does_not_burn_attempt(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire
) -> None:
    """A rejected (missing-mandatory) READY submission must not persist anything.

    An admission "attempt" is the existence of an EventQuestionnaireSubmission row, so the
    submit endpoint rolling back before creating one is what protects the limited
    ``max_attempts``. Regression guard for #670.
    """
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {"questionnaire_id": str(event_questionnaire.pk), "status": "ready"}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 400
    # Neither the submission nor the attempt-tracking row may be written.
    assert QuestionnaireSubmission.objects.count() == 0
    assert EventQuestionnaireSubmission.objects.count() == 0


def test_submit_questionnaire_anonymous_fails(
    client: Client, public_event: Event, event_questionnaire: Questionnaire
) -> None:
    """Test an anonymous user cannot submit a questionnaire."""
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
    }
    response = client.post(url, data=json.dumps(payload), content_type="application/json")
    # This should fail because the service layer expects a RevelUser, not AnonymousUser.
    # The generic exception handler catches this and returns a 400.
    assert response.status_code == 401


def test_submit_questionnaire_fails_after_deadline(
    nonmember_client: Client, public_event: Event, event_questionnaire: Questionnaire
) -> None:
    """Test submitting a questionnaire fails when application deadline has passed."""
    public_event.apply_before = timezone.now() - timedelta(hours=1)
    public_event.save()

    mcq = event_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    assert "deadline has passed" in response.json()["detail"]
    assert QuestionnaireSubmission.objects.count() == 0


def _post_ready_submission(client: Client, event: Event, questionnaire: Questionnaire) -> t.Any:
    mcq = questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": event.pk, "questionnaire_id": questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    return client.post(url, data=json.dumps(payload), content_type="application/json")


@pytest.mark.parametrize("waives", [True, False])
def test_submit_questionnaire_after_deadline_depends_on_invitation_waiver(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    public_event: Event,
    event_questionnaire: Questionnaire,
    waives: bool,
) -> None:
    """An invitation that waives the apply deadline lets the user submit after it; otherwise 400 (#1958)."""
    public_event.apply_before = timezone.now() - timedelta(hours=1)
    public_event.save()
    EventInvitation.objects.create(event=public_event, user=nonmember_user, waives_apply_deadline=waives)

    response = _post_ready_submission(nonmember_client, public_event, event_questionnaire)

    if waives:
        assert response.status_code == 200
        assert QuestionnaireSubmission.objects.count() == 1
    else:
        assert response.status_code == 400
        assert "deadline has passed" in response.json()["detail"]
        assert QuestionnaireSubmission.objects.count() == 0


def test_submit_questionnaire_after_deadline_with_token_claimed_waiver(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    public_event: Event,
    organization_owner_user: RevelUser,
    event_questionnaire: Questionnaire,
) -> None:
    """An invitation claimed from a token that carries the waiver also allows a late submit (#1958)."""
    public_event.apply_before = timezone.now() - timedelta(hours=1)
    public_event.save()
    token = token_service.create_event_token(
        event=public_event,
        issuer=organization_owner_user,
        grants_invitation=True,
        invitation_payload={"waives_apply_deadline": True},
    )
    assert token_service.claim_invitation(nonmember_user, str(token.pk)) is not None

    response = _post_ready_submission(nonmember_client, public_event, event_questionnaire)

    assert response.status_code == 200
    assert QuestionnaireSubmission.objects.count() == 1


@patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay")
def test_submit_questionnaire_succeeds_before_deadline(
    mock_evaluate_task: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
) -> None:
    """Test submitting a questionnaire succeeds when deadline has not passed."""
    public_event.apply_before = timezone.now() + timedelta(hours=1)
    public_event.save()

    mcq = event_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    assert QuestionnaireSubmission.objects.count() == 1


@patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay")
def test_submit_questionnaire_succeeds_without_deadline_when_event_in_future(
    mock_evaluate_task: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
) -> None:
    """Test submitting a questionnaire succeeds when no deadline is set and event is in future."""
    assert public_event.apply_before is None

    mcq = event_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    assert QuestionnaireSubmission.objects.count() == 1


@patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay")
def test_submit_questionnaire_fails_when_event_start_passed(
    mock_evaluate_task: MagicMock,
    nonmember_client: Client,
    public_event: Event,
    event_questionnaire: Questionnaire,
) -> None:
    """Test submitting a questionnaire fails when apply_before is None but event start has passed."""
    public_event.apply_before = None
    public_event.start = timezone.now() - timedelta(hours=1)
    public_event.end = timezone.now() + timedelta(hours=23)
    public_event.save()

    mcq = event_questionnaire.multiplechoicequestion_questions.first()
    option = mcq.options.first()  # type: ignore[union-attr]
    url = reverse(
        "api:submit_questionnaire",
        kwargs={"event_id": public_event.pk, "questionnaire_id": event_questionnaire.pk},
    )
    payload = {
        "questionnaire_id": str(event_questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],  # type: ignore[union-attr]
        "free_text_answers": [],
    }
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    assert "deadline" in response.json()["detail"].lower()
