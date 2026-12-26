"""Tests for one admission questionnaire shared by two events: submit and RSVP over HTTP."""

import json
import typing as t
from datetime import datetime, timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventQuestionnaireSubmission,
    EventRSVP,
    Organization,
    OrganizationQuestionnaire,
)
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

Status = QuestionnaireEvaluation.QuestionnaireEvaluationStatus


def _rsvp_event(organization: Organization, start: datetime, name: str) -> Event:
    """Create an open public event that takes RSVPs."""
    return Event.objects.create(
        organization=organization,
        name=name,
        slug=name,
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        status="open",
        requires_ticket=False,
        start=start,
        end=start + timedelta(days=1),
    )


@pytest.fixture
def event_a(organization: Organization, next_week: datetime) -> Event:
    """First RSVP event that uses the questionnaire."""
    return _rsvp_event(organization, next_week, "event-a")


@pytest.fixture
def event_b(organization: Organization, next_week: datetime) -> Event:
    """Second RSVP event that uses the questionnaire."""
    return _rsvp_event(organization, next_week, "event-b")


@pytest.fixture
def shared_oq(organization: Organization, event_a: Event, event_b: Event) -> OrganizationQuestionnaire:
    """A manually evaluated admission questionnaire linked to both events."""
    questionnaire = Questionnaire.objects.create(
        name="Shared",
        status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL,
        max_attempts=1,
    )
    org_questionnaire = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        requires_evaluation=True,
    )
    org_questionnaire.events.add(event_a, event_b)
    return org_questionnaire


def _configure(oq: OrganizationQuestionnaire, max_attempts: int, can_retake_after: timedelta | None = None) -> None:
    """Set the retake policy of the questionnaire."""
    oq.questionnaire.max_attempts = max_attempts
    oq.questionnaire.can_retake_after = can_retake_after
    oq.questionnaire.save()


def _past_submission(
    oq: OrganizationQuestionnaire,
    user: RevelUser,
    event: Event,
    status: QuestionnaireEvaluation.QuestionnaireEvaluationStatus,
    age: timedelta = timedelta(hours=1),
) -> QuestionnaireSubmission:
    """Create a READY submission for an event, with its evaluation and tracking row."""
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=oq.questionnaire,
        user=user,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        # Whole seconds: the JSON response does not keep microseconds.
        submitted_at=(timezone.now() - age).replace(microsecond=0),
    )
    QuestionnaireEvaluation.objects.create(submission=submission, status=status)
    EventQuestionnaireSubmission.objects.create(
        user=user,
        event=event,
        questionnaire=oq.questionnaire,
        submission=submission,
        questionnaire_type=oq.questionnaire_type,
    )
    return submission


def _submit(client: Client, event: Event, oq: OrganizationQuestionnaire) -> t.Any:
    """Submit the questionnaire for an event."""
    url = reverse("api:submit_questionnaire", kwargs={"event_id": event.pk, "questionnaire_id": oq.questionnaire_id})
    payload = {"questionnaire_id": str(oq.questionnaire_id), "status": "ready"}
    return client.post(url, data=json.dumps(payload), content_type="application/json")


def _rsvp(client: Client, event: Event) -> t.Any:
    """RSVP yes to an event."""
    url = reverse("api:rsvp_event", kwargs={"event_id": event.pk, "answer": "yes"})
    return client.post(url, content_type="application/json")


def _assert_submitted(response: t.Any, user: RevelUser, event: Event, expected_total: int) -> None:
    """Check that a submit succeeded and stored a submission tracked against the event."""
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "ready"
    assert QuestionnaireSubmission.objects.filter(user=user).count() == expected_total
    assert EventQuestionnaireSubmission.objects.filter(user=user).count() == expected_total
    newest = QuestionnaireSubmission.objects.filter(user=user).order_by("-submitted_at")[0]
    assert EventQuestionnaireSubmission.objects.get(submission=newest).event_id == event.pk


def _assert_refused(response: t.Any, user: RevelUser, detail: str, expected_total: int) -> None:
    """Check that a submit returned 400 with the detail and stored nothing."""
    assert response.status_code == 400, response.content
    assert detail in response.json()["detail"]
    assert QuestionnaireSubmission.objects.filter(user=user).count() == expected_total
    assert EventQuestionnaireSubmission.objects.filter(user=user).count() == expected_total


def test_attempt_cap_applies_across_events(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """A rejection through one event uses the only attempt for the other event."""
    _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED)

    response = _submit(nonmember_client, event_b, shared_oq)
    _assert_refused(response, nonmember_user, "You have reached the maximum number of attempts.", 1)

    response = _rsvp(nonmember_client, event_b)
    assert response.status_code == 400, response.content
    assert response.json()["allowed"] is False
    assert response.json()["reason_code"] == "questionnaire_failed"
    assert not EventRSVP.objects.filter(user=nonmember_user).exists()


def test_cooldown_applies_across_events(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """A recent rejection through one event starts the waiting period for the other event."""
    _configure(shared_oq, max_attempts=0, can_retake_after=timedelta(days=1))
    submission = _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED, age=timedelta(hours=1))
    assert submission.submitted_at is not None

    response = _submit(nonmember_client, event_b, shared_oq)
    _assert_refused(response, nonmember_user, "You can retry after", 1)

    response = _rsvp(nonmember_client, event_b)
    assert response.status_code == 400, response.content
    data = response.json()
    assert data["allowed"] is False
    assert data["next_step"] == "wait_to_retake_questionnaire"
    assert datetime.fromisoformat(data["retry_on"]) == submission.submitted_at + timedelta(days=1)
    assert not EventRSVP.objects.filter(user=nonmember_user).exists()


def test_elapsed_cooldown_allows_submit_through_other_event(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """After the waiting period, the user can submit again through the other event."""
    _configure(shared_oq, max_attempts=0, can_retake_after=timedelta(days=1))
    _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED, age=timedelta(days=2))

    _assert_submitted(_submit(nonmember_client, event_b, shared_oq), nonmember_user, event_b, 2)


def test_attempts_are_counted_over_both_events(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """With two attempts, one through each event uses both."""
    _configure(shared_oq, max_attempts=2)
    first = _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED)

    _assert_submitted(_submit(nonmember_client, event_b, shared_oq), nonmember_user, event_b, 2)

    second = QuestionnaireSubmission.objects.exclude(pk=first.pk).get(user=nonmember_user)
    QuestionnaireEvaluation.objects.update_or_create(submission=second, defaults={"status": Status.REJECTED})

    response = _submit(nonmember_client, event_a, shared_oq)
    _assert_refused(response, nonmember_user, "You have reached the maximum number of attempts.", 2)


def test_later_approval_admits_to_both_events(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """The newest submission decides: an approval after a rejection admits to both events."""
    _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED, age=timedelta(days=2))
    _past_submission(shared_oq, nonmember_user, event_b, Status.APPROVED, age=timedelta(hours=1))

    for event in (event_a, event_b):
        response = _rsvp(nonmember_client, event)
        assert response.status_code == 200, response.content
        assert response.json()["status"] == "yes"
        assert EventRSVP.objects.filter(user=nonmember_user, event=event, status="yes").exists()


def test_approval_is_shared_between_events(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """An approval through one event admits to the other and needs no new submission."""
    _past_submission(shared_oq, nonmember_user, event_a, Status.APPROVED)

    response = _submit(nonmember_client, event_b, shared_oq)
    _assert_refused(response, nonmember_user, "Your questionnaire has already been approved.", 1)

    response = _rsvp(nonmember_client, event_b)
    assert response.status_code == 200, response.content
    assert EventRSVP.objects.filter(user=nonmember_user, event=event_b, status="yes").exists()


def test_per_event_questionnaire_counts_attempts_per_event(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """A per-event questionnaire keeps separate attempts for each event."""
    shared_oq.per_event = True
    shared_oq.save()
    _past_submission(shared_oq, nonmember_user, event_a, Status.REJECTED)

    _assert_submitted(_submit(nonmember_client, event_b, shared_oq), nonmember_user, event_b, 2)

    response = _submit(nonmember_client, event_a, shared_oq)
    _assert_refused(response, nonmember_user, "You have reached the maximum number of attempts.", 2)


def test_pending_review_blocks_submit_through_other_event(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """A submission that waits for review through one event blocks a new one through the other."""
    _past_submission(shared_oq, nonmember_user, event_a, Status.PENDING_REVIEW)

    response = _submit(nonmember_client, event_b, shared_oq)
    _assert_refused(response, nonmember_user, "You have a submission pending evaluation.", 1)


def _newer_draft(oq: OrganizationQuestionnaire, user: RevelUser) -> None:
    """Save a draft after the last submission."""
    QuestionnaireSubmission.objects.create(
        questionnaire=oq.questionnaire,
        user=user,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT,
    )


def test_newer_draft_keeps_the_approval(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
) -> None:
    """An approval through one event admits to the other, also when the user saved a draft later."""
    _past_submission(shared_oq, nonmember_user, event_a, Status.APPROVED)
    _newer_draft(shared_oq, nonmember_user)

    response = _rsvp(nonmember_client, event_b)

    assert response.status_code == 200, response.content
    assert EventRSVP.objects.filter(user=nonmember_user, event=event_b, status="yes").exists()


@pytest.mark.parametrize(
    ("status", "reason_code"),
    [(Status.APPROVED, "questionnaire_missing"), (Status.REJECTED, "questionnaire_failed")],
    ids=["expired-approval", "rejection"],
)
def test_newer_draft_does_not_replace_the_newest_decision(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    event_a: Event,
    event_b: Event,
    shared_oq: OrganizationQuestionnaire,
    status: QuestionnaireEvaluation.QuestionnaireEvaluationStatus,
    reason_code: str,
) -> None:
    """An expired approval or a rejection decides for the other event as it does without a draft."""
    OrganizationQuestionnaire.objects.filter(pk=shared_oq.pk).update(max_submission_age=timedelta(days=1))
    submission = _past_submission(shared_oq, nonmember_user, event_a, status, age=timedelta(days=3))
    QuestionnaireEvaluation.objects.filter(submission=submission).update(updated_at=timezone.now() - timedelta(days=2))
    _newer_draft(shared_oq, nonmember_user)

    response = _rsvp(nonmember_client, event_b)

    assert response.status_code == 400, response.content
    assert response.json()["reason_code"] == reason_code
    assert not EventRSVP.objects.filter(user=nonmember_user).exists()
