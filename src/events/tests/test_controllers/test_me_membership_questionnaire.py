"""Tests for /me/organizations/{slug}/membership-questionnaire/{questionnaire_id}[/submit]."""

import json
import re
import typing as t
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.exceptions import TurnstileFailedError
from accounts.models import RevelUser
from events.models import MembershipTier, Organization, OrganizationQuestionnaire
from events.service import membership_questionnaire_service
from questionnaires.models import (
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import QuestionnaireSubmissionSchema
from questionnaires.service.submission_service import SubmissionService

pytestmark = pytest.mark.django_db

EVAL_TASK = "events.service.membership_questionnaire_service.evaluate_questionnaire_submission.delay"


@pytest.fixture(autouse=True)
def open_org(organization: Organization) -> None:
    """Make the org publicly visible so ``Organization.for_user`` returns it."""
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save(update_fields=["visibility", "accept_membership_requests"])


def _questionnaire(name: str = "Membership Q") -> Questionnaire:
    """A published questionnaire with one mandatory MCQ and one optional FTQ."""
    q = Questionnaire.objects.create(name=name, status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    mcq = MultipleChoiceQuestion.objects.create(questionnaire=q, question="Mandatory MCQ", is_mandatory=True)
    MultipleChoiceOption.objects.create(question=mcq, option="Correct", is_correct=True)
    FreeTextQuestion.objects.create(questionnaire=q, question="Optional FTQ", is_mandatory=False)
    return q


def _wrap(
    organization: Organization,
    questionnaire: Questionnaire,
    **kwargs: t.Any,
) -> OrganizationQuestionnaire:
    return OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
        **kwargs,
    )


@pytest.fixture
def membership_questionnaire(organization: Organization) -> Questionnaire:
    """The org's default membership questionnaire."""
    q = _questionnaire()
    organization.default_membership_questionnaire = _wrap(organization, q)
    organization.save(update_fields=["default_membership_questionnaire"])
    return q


def _get_url(organization: Organization, questionnaire_id: uuid.UUID) -> str:
    return reverse(
        "api:get_membership_questionnaire",
        kwargs={"slug": organization.slug, "questionnaire_id": questionnaire_id},
    )


def _submit_url(organization: Organization, questionnaire_id: uuid.UUID) -> str:
    return reverse(
        "api:submit_membership_questionnaire",
        kwargs={"slug": organization.slug, "questionnaire_id": questionnaire_id},
    )


def _payload(questionnaire: Questionnaire, status: str = "ready", answer: bool = True) -> str:
    body: dict[str, t.Any] = {"questionnaire_id": str(questionnaire.pk), "status": status}
    if answer:
        mcq = questionnaire.multiplechoicequestion_questions.first()
        assert mcq is not None
        option = mcq.options.first()
        assert option is not None
        body["multiple_choice_answers"] = [{"question_id": str(mcq.id), "options_id": [str(option.id)]}]
    return json.dumps(body)


def _ready_submission(
    user: RevelUser,
    questionnaire: Questionnaire,
    *,
    submitted_at: t.Any = None,
) -> QuestionnaireSubmission:
    return QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=questionnaire,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=submitted_at or timezone.now(),
    )


# --- GET ---------------------------------------------------------------------


def test_get_membership_questionnaire_success(
    nonmember_client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """The org default membership questionnaire is fetchable by any user who can see the org."""
    response = nonmember_client.get(_get_url(organization, membership_questionnaire.pk))
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["id"] == str(membership_questionnaire.pk)
    assert len(data["multiple_choice_questions"]) == 1
    assert len(data["free_text_questions"]) == 1


def test_get_membership_questionnaire_via_tier_override(nonmember_client: Client, organization: Organization) -> None:
    """A tier-level override is reachable even when the org has no default."""
    q = _questionnaire("Tier Q")
    tier = MembershipTier.objects.create(
        organization=organization, name="Student", membership_questionnaire=_wrap(organization, q)
    )
    assert tier.membership_questionnaire_id is not None
    assert organization.default_membership_questionnaire_id is None

    response = nonmember_client.get(_get_url(organization, q.pk))
    assert response.status_code == 200, response.content
    assert response.json()["id"] == str(q.pk)


def test_get_unlinked_org_questionnaire_returns_404(nonmember_client: Client, organization: Organization) -> None:
    """A MEMBERSHIP questionnaire of the org that nothing points at is not reachable."""
    q = _questionnaire("Orphan")
    _wrap(organization, q)

    response = nonmember_client.get(_get_url(organization, q.pk))
    assert response.status_code == 404


def test_get_admission_questionnaire_returns_404(
    nonmember_client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """An unrelated (admission) questionnaire of the same org is not leaked here."""
    other = _questionnaire("Admission")
    OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=other)

    response = nonmember_client.get(_get_url(organization, other.pk))
    assert response.status_code == 404


def test_get_foreign_org_questionnaire_returns_404(
    nonmember_client: Client, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """Another org's default membership questionnaire is not reachable via this org's slug."""
    other_org = Organization.objects.create(
        name="Other",
        slug="other",
        owner=organization_owner_user,
        visibility=Organization.Visibility.PUBLIC,
    )
    q = _questionnaire("Foreign")
    other_org.default_membership_questionnaire = _wrap(other_org, q)
    other_org.save(update_fields=["default_membership_questionnaire"])

    response = nonmember_client.get(_get_url(organization, q.pk))
    assert response.status_code == 404


def test_get_nonexistent_questionnaire_returns_404(nonmember_client: Client, organization: Organization) -> None:
    """An unknown questionnaire id is a 404."""
    response = nonmember_client.get(_get_url(organization, uuid.uuid4()))
    assert response.status_code == 404


def test_get_invisible_org_returns_404(
    nonmember_client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """A private org is a 404, mirroring join-eligibility's anti-enumeration posture."""
    organization.visibility = Organization.Visibility.MEMBERS_ONLY
    organization.save(update_fields=["visibility"])

    response = nonmember_client.get(_get_url(organization, membership_questionnaire.pk))
    assert response.status_code == 404


def test_get_anonymous_returns_401(
    client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """Fetching requires authentication."""
    response = client.get(_get_url(organization, membership_questionnaire.pk))
    assert response.status_code == 401


# --- POST /submit ------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@patch(EVAL_TASK)
def test_submit_success_queues_evaluation(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """A ready submission is persisted and its evaluation queued.

    Uses ``transaction=True`` because the evaluation task is dispatched via
    ``transaction.on_commit``; in default pytest-django mode the wrapping
    transaction is rolled back and the callback never fires.
    """
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["questionnaire_id"] == str(membership_questionnaire.pk)
    assert data["status"] == "ready"
    assert data["requires_evaluation"] is True
    assert data["submitted_at"]
    # The union's evaluation member is not used by this endpoint.
    assert "score" not in data

    assert QuestionnaireSubmission.objects.count() == 1
    submission = QuestionnaireSubmission.objects.get()
    assert submission.user_id == nonmember_user.pk
    mock_evaluate.assert_called_once_with(str(submission.pk))


@pytest.mark.django_db(transaction=True)
@patch(EVAL_TASK)
def test_submit_no_evaluation_required_does_not_queue(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    organization: Organization,
) -> None:
    """``requires_evaluation=False`` submissions are stored without triggering the LLM.

    Uses ``transaction=True`` — the mirror image of the test above — so that
    ``assert_not_called`` stays meaningful: the dispatch is an ``on_commit``
    callback, which in default pytest-django mode never fires, and the assertion
    would pass even if the ``requires_evaluation`` gate were removed.
    """
    q = _questionnaire("No eval")
    organization.default_membership_questionnaire = _wrap(organization, q, requires_evaluation=False)
    organization.save(update_fields=["default_membership_questionnaire"])

    response = nonmember_client.post(_submit_url(organization, q.pk), data=_payload(q), content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["requires_evaluation"] is False
    mock_evaluate.assert_not_called()


def test_submit_missing_mandatory_answer_returns_400(
    nonmember_client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """A ready submission without the mandatory answer is rejected and persists nothing."""
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire, answer=False),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "mandatory" in response.json()["detail"].lower()
    assert QuestionnaireSubmission.objects.count() == 0


def test_submit_unlinked_questionnaire_returns_404(nonmember_client: Client, organization: Organization) -> None:
    """The submit guard is the same as the fetch guard."""
    q = _questionnaire("Orphan")
    _wrap(organization, q)

    response = nonmember_client.post(_submit_url(organization, q.pk), data=_payload(q), content_type="application/json")
    assert response.status_code == 404
    assert QuestionnaireSubmission.objects.count() == 0


def test_submit_anonymous_returns_401(
    client: Client, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """Submitting requires authentication."""
    response = client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 401
    assert QuestionnaireSubmission.objects.count() == 0


def test_submit_while_evaluation_pending_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """A submission awaiting evaluation blocks a second attempt."""
    _ready_submission(nonmember_user, membership_questionnaire)

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "pending evaluation" in response.json()["detail"]
    assert QuestionnaireSubmission.objects.count() == 1


def test_submit_when_already_approved_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """An approved (still fresh) submission blocks another attempt."""
    submission = _ready_submission(nonmember_user, membership_questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "already been approved" in response.json()["detail"]


@patch(EVAL_TASK)
def test_submit_when_approval_is_stale_is_allowed(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
) -> None:
    """An approval older than ``max_submission_age`` re-opens submission (the gate asks again)."""
    q = _questionnaire("Ages out")
    oq = _wrap(organization, q, max_submission_age=timedelta(days=1))
    organization.default_membership_questionnaire = oq
    organization.save(update_fields=["default_membership_questionnaire"])

    submission = _ready_submission(nonmember_user, q, submitted_at=timezone.now() - timedelta(days=30))
    evaluation = QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
    )
    QuestionnaireEvaluation.objects.filter(pk=evaluation.pk).update(updated_at=timezone.now() - timedelta(days=30))

    response = nonmember_client.post(_submit_url(organization, q.pk), data=_payload(q), content_type="application/json")
    assert response.status_code == 200, response.content
    assert QuestionnaireSubmission.objects.filter(user=nonmember_user, questionnaire=q).count() == 2


def test_submit_second_time_without_evaluation_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
) -> None:
    """With ``requires_evaluation=False`` one ready submission is final."""
    q = _questionnaire("No eval")
    organization.default_membership_questionnaire = _wrap(organization, q, requires_evaluation=False)
    organization.save(update_fields=["default_membership_questionnaire"])
    _ready_submission(nonmember_user, q)

    response = nonmember_client.post(_submit_url(organization, q.pk), data=_payload(q), content_type="application/json")
    assert response.status_code == 400
    assert "already submitted" in response.json()["detail"]


@patch(EVAL_TASK)
def test_submit_after_rejection_without_cooldown_is_accepted(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """NULL ``can_retake_after`` means "no cooldown": ``max_attempts`` alone caps retakes (frontend#1159)."""
    assert membership_questionnaire.can_retake_after is None
    membership_questionnaire.max_attempts = 2
    membership_questionnaire.save(update_fields=["max_attempts"])
    submission = _ready_submission(nonmember_user, membership_questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert QuestionnaireSubmission.objects.filter(user=nonmember_user).count() == 2


def test_submit_after_rejection_without_cooldown_at_attempts_cap_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """With no cooldown, reaching ``max_attempts`` still blocks the retake."""
    membership_questionnaire.max_attempts = 1
    membership_questionnaire.save(update_fields=["max_attempts"])
    submission = _ready_submission(nonmember_user, membership_questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "maximum number of attempts" in response.json()["detail"]


def test_submit_after_rejection_during_cooldown_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """A rejected attempt inside the cooldown window is refused."""
    membership_questionnaire.can_retake_after = timedelta(days=7)
    membership_questionnaire.save(update_fields=["can_retake_after"])
    submission = _ready_submission(nonmember_user, membership_questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "You can retry after" in response.json()["detail"]


@patch(EVAL_TASK)
def test_submit_after_rejection_once_cooldown_elapsed(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """Once the cooldown has elapsed a retake is accepted."""
    membership_questionnaire.can_retake_after = timedelta(hours=1)
    membership_questionnaire.save(update_fields=["can_retake_after"])
    submission = _ready_submission(
        nonmember_user, membership_questionnaire, submitted_at=timezone.now() - timedelta(days=1)
    )
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert QuestionnaireSubmission.objects.filter(user=nonmember_user).count() == 2


def test_submit_after_rejection_with_attempts_exhausted_returns_400(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """``max_attempts`` caps retakes even when the cooldown has elapsed."""
    membership_questionnaire.can_retake_after = timedelta(hours=1)
    membership_questionnaire.max_attempts = 1
    membership_questionnaire.save(update_fields=["can_retake_after", "max_attempts"])
    submission = _ready_submission(
        nonmember_user, membership_questionnaire, submitted_at=timezone.now() - timedelta(days=1)
    )
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "maximum number of attempts" in response.json()["detail"]
    assert QuestionnaireSubmission.objects.filter(user=nonmember_user).count() == 1


def test_submit_unblocks_join_eligibility(nonmember_client: Client, organization: Organization) -> None:
    """The whole point of #783: submitting clears the SUBMIT_QUESTIONNAIRE dead end."""
    q = _questionnaire("Gatekeeper")
    organization.default_membership_questionnaire = _wrap(organization, q, requires_evaluation=False)
    organization.save(update_fields=["default_membership_questionnaire"])
    eligibility_url = reverse("api:get_join_eligibility", kwargs={"slug": organization.slug})

    before = nonmember_client.get(eligibility_url)
    assert before.status_code == 200
    assert before.json()["next_step"] == "submit_questionnaire"
    assert before.json()["questionnaire_id"] == str(q.pk)

    submitted = nonmember_client.post(
        _submit_url(organization, q.pk), data=_payload(q), content_type="application/json"
    )
    assert submitted.status_code == 200, submitted.content

    after = nonmember_client.get(eligibility_url)
    assert after.status_code == 200
    assert after.json()["allowed"] is True


@patch(EVAL_TASK)
def test_submit_draft_skips_retake_validation(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    nonmember_user: RevelUser,
    organization: Organization,
    membership_questionnaire: Questionnaire,
) -> None:
    """A draft save is never gated by the retake policy and never queues evaluation."""
    _ready_submission(nonmember_user, membership_questionnaire)

    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire, status="draft"),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["status"] == "draft"
    mock_evaluate.assert_not_called()


# --- Turnstile (#1822) --------------------------------------------------------


@pytest.fixture
def turnstile_on(settings: t.Any) -> t.Any:
    settings.TURNSTILE_SITE_KEY = "site-key"
    settings.TURNSTILE_SECRET_KEY = "secret-key"
    return settings


@patch(EVAL_TASK)
def test_submit_without_token_rejected_when_turnstile_on(
    mock_evaluate: MagicMock,
    nonmember_client: Client,
    organization: Organization,
    membership_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    """Turnstile on + no token -> 400, no submission row, no evaluation."""
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "Bot verification failed. Please try again."}
    assert QuestionnaireSubmission.objects.count() == 0
    mock_evaluate.assert_not_called()


@patch("accounts.service.turnstile.verify_turnstile")
def test_submit_with_token_verifies_it(
    mock_verify: MagicMock,
    nonmember_client: Client,
    organization: Organization,
    membership_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    body = json.loads(_payload(membership_questionnaire))
    body["turnstile_token"] = "tok"
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=json.dumps(body),
        content_type="application/json",
        REMOTE_ADDR="9.9.9.9",
    )
    assert response.status_code == 200, response.content
    mock_verify.assert_called_once_with("tok", "9.9.9.9")


def test_draft_save_needs_no_token(
    nonmember_client: Client,
    organization: Organization,
    membership_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=_payload(membership_questionnaire, status="draft"),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def test_draft_cannot_become_ready_without_a_token(
    nonmember_client: Client,
    organization: Organization,
    membership_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    """A tokenless draft is saved, but finalizing it without a token is refused and the draft stays a draft."""
    url = _submit_url(organization, membership_questionnaire.pk)
    draft = nonmember_client.post(
        url, data=_payload(membership_questionnaire, status="draft"), content_type="application/json"
    )
    assert draft.status_code == 200, draft.content

    ready = nonmember_client.post(url, data=_payload(membership_questionnaire), content_type="application/json")

    assert ready.status_code == 400
    assert ready.json() == {"detail": "Bot verification failed. Please try again."}
    statuses = list(QuestionnaireSubmission.objects.values_list("status", flat=True))
    assert statuses == [QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT]


@patch(
    "accounts.service.turnstile.verify_turnstile",
    side_effect=TurnstileFailedError("Bot verification failed. Please try again."),
)
def test_submit_with_rejected_token_returns_400(
    mock_verify: MagicMock,
    nonmember_client: Client,
    organization: Organization,
    membership_questionnaire: Questionnaire,
    turnstile_on: t.Any,
) -> None:
    body = json.loads(_payload(membership_questionnaire))
    body["turnstile_token"] = "bad"
    response = nonmember_client.post(
        _submit_url(organization, membership_questionnaire.pk),
        data=json.dumps(body),
        content_type="application/json",
    )
    assert response.status_code == 400
    mock_verify.assert_called_once()
    assert QuestionnaireSubmission.objects.count() == 0


_LOCK_SQL = re.compile(r"SELECT pg_advisory_xact_lock\(7314003, hashtext\(")


def _service_submit_queries(
    user: RevelUser, organization: Organization, questionnaire: Questionnaire, status: str
) -> list[str]:
    org_questionnaire = OrganizationQuestionnaire.objects.get(organization=organization, questionnaire=questionnaire)
    schema = QuestionnaireSubmissionSchema.model_validate_json(_payload(questionnaire, status=status))
    with patch(EVAL_TASK), CaptureQueriesContext(connection) as captured:
        membership_questionnaire_service.submit_membership_questionnaire(
            user=user,
            org_questionnaire=org_questionnaire,
            questionnaire_service=SubmissionService(questionnaire.pk),
            submission_schema=schema,
        )
    return [q["sql"] for q in captured.captured_queries]


def test_ready_submit_locks_before_reading_submissions(
    nonmember_user: RevelUser, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    """The lock query comes before the first query that reads the user's earlier submissions."""
    sqls = _service_submit_queries(nonmember_user, organization, membership_questionnaire, "ready")
    lock_at = [i for i, sql in enumerate(sqls) if _LOCK_SQL.search(sql)]
    read_at = [
        i for i, sql in enumerate(sqls) if sql.startswith("SELECT") and "questionnaires_questionnairesubmission" in sql
    ]
    assert len(lock_at) == 1
    assert read_at
    assert lock_at[0] < read_at[0]


def test_draft_submit_takes_no_lock(
    nonmember_user: RevelUser, organization: Organization, membership_questionnaire: Questionnaire
) -> None:
    sqls = _service_submit_queries(nonmember_user, organization, membership_questionnaire, "draft")
    assert not any(_LOCK_SQL.search(sql) for sql in sqls)
