"""test_schema.py: Unit tests for questionnaire schemas."""

from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from accounts.models import RevelUser
from events.models import OrganizationQuestionnaire
from events.schema import OrganizationQuestionnaireUpdateSchema
from questionnaires.models import (
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import (
    EvaluationCreateSchema,
    EvaluationResponseSchema,
    FreeTextQuestionCreateSchema,
    QuestionAnswerDetailSchema,
    QuestionnaireCreateSchema,
    SubmissionListItemSchema,
    resolve_requires_evaluation,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def evaluation_user() -> RevelUser:
    """Provides a user for evaluating submissions."""
    return RevelUser.objects.create_user(username="evaluator", email="evaluator@example.com", password="password")


def test_submission_list_item_schema_resolve_user(questionnaire: Questionnaire) -> None:
    """Test that SubmissionListItemSchema resolves user object correctly."""
    user = RevelUser.objects.create_user(
        username="testuser",
        email="test@example.com",
        first_name="John",
        last_name="Doe",
        preferred_name="Johnny",
    )
    user.pronouns = "he/him"
    user.save()
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)

    user_schema = SubmissionListItemSchema.resolve_user(submission)

    assert user_schema.email == "test@example.com"
    assert user_schema.first_name == "John"
    assert user_schema.last_name == "Doe"
    assert user_schema.preferred_name == "Johnny"
    assert user_schema.pronouns == "he/him"
    assert user_schema.display_name == "Johnny"  # Uses preferred_name when available


def test_submission_list_item_schema_resolve_questionnaire_name(questionnaire: Questionnaire, user: RevelUser) -> None:
    """Test that SubmissionListItemSchema resolves questionnaire name correctly."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)

    questionnaire_name = SubmissionListItemSchema.resolve_questionnaire_name(submission)

    assert questionnaire_name == questionnaire.name


def test_submission_list_item_schema_resolve_evaluation_status_with_evaluation(
    questionnaire: Questionnaire, user: RevelUser, evaluation_user: RevelUser
) -> None:
    """Test that SubmissionListItemSchema resolves evaluation status when evaluation exists."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        evaluator=evaluation_user,
    )
    submission.refresh_from_db()

    evaluation_status = SubmissionListItemSchema.resolve_evaluation_status(submission)

    assert evaluation_status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED


def test_submission_list_item_schema_resolve_evaluation_status_without_evaluation(
    questionnaire: Questionnaire, user: RevelUser
) -> None:
    """Test that SubmissionListItemSchema resolves evaluation status when no evaluation exists."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)

    evaluation_status = SubmissionListItemSchema.resolve_evaluation_status(submission)

    assert evaluation_status is None


def test_submission_list_item_schema_resolve_evaluation_score_with_evaluation(
    questionnaire: Questionnaire, user: RevelUser, evaluation_user: RevelUser
) -> None:
    """Test that SubmissionListItemSchema resolves evaluation score when evaluation exists."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        score=Decimal("87.50"),
        evaluator=evaluation_user,
    )
    submission.refresh_from_db()

    evaluation_score = SubmissionListItemSchema.resolve_evaluation_score(submission)

    assert evaluation_score == Decimal("87.50")


def test_submission_list_item_schema_resolve_evaluation_score_without_evaluation(
    questionnaire: Questionnaire, user: RevelUser
) -> None:
    """Test that SubmissionListItemSchema resolves evaluation score when no evaluation exists."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)

    evaluation_score = SubmissionListItemSchema.resolve_evaluation_score(submission)

    assert evaluation_score is None


def test_resolve_requires_evaluation_true_when_no_org_wrapper(questionnaire: Questionnaire, user: RevelUser) -> None:
    """A questionnaire with no OrganizationQuestionnaire wrapper defaults to True (#508)."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)

    assert resolve_requires_evaluation(submission) is True


def test_resolve_requires_evaluation_true_when_org_requires_it(
    org_questionnaire: OrganizationQuestionnaire, user: RevelUser
) -> None:
    """When the org wrapper requires evaluation (default), the resolver returns True (#508)."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=org_questionnaire.questionnaire)

    assert resolve_requires_evaluation(submission) is True


def test_resolve_requires_evaluation_false_when_org_does_not_require_it(
    org_questionnaire: OrganizationQuestionnaire, user: RevelUser
) -> None:
    """When the org wrapper has requires_evaluation=False, the resolver returns False (#508)."""
    org_questionnaire.requires_evaluation = False
    org_questionnaire.save(update_fields=["requires_evaluation"])
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=org_questionnaire.questionnaire)

    assert resolve_requires_evaluation(submission) is False
    # The schema static resolver delegates to the shared helper.
    assert SubmissionListItemSchema.resolve_requires_evaluation(submission) is False


def test_question_answer_detail_schema_multiple_choice() -> None:
    """Test that QuestionAnswerDetailSchema works for multiple choice questions."""
    import uuid

    option_id = uuid.uuid4()
    schema = QuestionAnswerDetailSchema(
        question_id=uuid.uuid4(),
        question_text="What is your favorite color?",
        question_type="multiple_choice",
        answer_content=[{"option_id": option_id, "option_text": "Blue", "is_correct": True}],
    )

    assert schema.question_type == "multiple_choice"
    assert isinstance(schema.answer_content, list)
    assert len(schema.answer_content) == 1
    assert schema.answer_content[0]["option_id"] == option_id
    assert schema.answer_content[0]["option_text"] == "Blue"
    assert schema.answer_content[0]["is_correct"] is True


def test_question_answer_detail_schema_free_text() -> None:
    """Test that QuestionAnswerDetailSchema works for free text questions."""
    import uuid

    schema = QuestionAnswerDetailSchema(
        question_id=uuid.uuid4(),
        question_text="Explain your reasoning.",
        question_type="free_text",
        answer_content=[{"answer": "This is my detailed explanation."}],
    )

    assert schema.question_type == "free_text"
    assert isinstance(schema.answer_content, list)
    assert len(schema.answer_content) == 1
    assert schema.answer_content[0]["answer"] == "This is my detailed explanation."
    assert "is_correct" not in schema.answer_content[0]


def test_evaluation_create_schema_valid() -> None:
    """Test that EvaluationCreateSchema validates correctly."""
    schema = EvaluationCreateSchema(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        score=Decimal("92.5"),
        comments="Excellent work!",
    )

    assert schema.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
    assert schema.score == Decimal("92.5")
    assert schema.comments == "Excellent work!"


def test_evaluation_create_schema_without_score() -> None:
    """Test that EvaluationCreateSchema works without score."""
    schema = EvaluationCreateSchema(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED, comments="Needs improvement", score=None
    )

    assert schema.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED
    assert schema.score is None
    assert schema.comments == "Needs improvement"


def test_evaluation_create_schema_score_validation() -> None:
    """Test that EvaluationCreateSchema validates score bounds."""
    import pytest
    from pydantic import ValidationError

    # Test score below minimum
    with pytest.raises(ValidationError):
        EvaluationCreateSchema(
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED, score=Decimal("-1.0")
        )

    # Test score above maximum
    with pytest.raises(ValidationError):
        EvaluationCreateSchema(
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED, score=Decimal("101.0")
        )

    # Test valid score at boundaries
    schema_min = EvaluationCreateSchema(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED, score=Decimal("0.0")
    )
    assert schema_min.score == Decimal("0.0")

    schema_max = EvaluationCreateSchema(
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED, score=Decimal("100.0")
    )
    assert schema_max.score == Decimal("100.0")


def test_evaluation_response_schema_from_model(
    questionnaire: Questionnaire, user: RevelUser, evaluation_user: RevelUser
) -> None:
    """Test that EvaluationResponseSchema works with model data."""
    submission = QuestionnaireSubmission.objects.create(user=user, questionnaire=questionnaire)
    evaluation = QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        score=Decimal("88.0"),
        comments="Well done",
        evaluator=evaluation_user,
    )

    # Test that the schema can be created from the model
    schema = EvaluationResponseSchema.from_orm(evaluation)

    assert schema.id == evaluation.id
    assert schema.submission_id == submission.id
    assert schema.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
    assert schema.score == Decimal("88.0")
    assert schema.comments == "Well done"
    assert schema.evaluator_id == evaluation_user.id
    assert schema.created_at == evaluation.created_at
    assert schema.updated_at == evaluation.updated_at


# --- Feature flag: FEATURE_LLM_EVALUATION ---


def test_create_schema_rejects_auto_eval_with_free_text_when_llm_disabled(settings: object) -> None:
    """Test that QuestionnaireCreateSchema rejects AUTOMATIC mode with free-text questions when LLM is disabled."""
    settings.FEATURE_LLM_EVALUATION = False  # type: ignore[attr-defined]
    with pytest.raises(ValidationError, match="llm_evaluation_disabled"):
        QuestionnaireCreateSchema(
            name="Test",
            min_score=Decimal(0),
            evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC,
            freetextquestion_questions=[FreeTextQuestionCreateSchema(question="Why?")],
            llm_guidelines="guidelines",
        )


def test_create_schema_rejects_hybrid_eval_with_free_text_when_llm_disabled(settings: object) -> None:
    """Test that QuestionnaireCreateSchema rejects HYBRID mode with free-text questions when LLM is disabled."""
    settings.FEATURE_LLM_EVALUATION = False  # type: ignore[attr-defined]
    with pytest.raises(ValidationError, match="llm_evaluation_disabled"):
        QuestionnaireCreateSchema(
            name="Test",
            min_score=Decimal(0),
            evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.HYBRID,
            freetextquestion_questions=[FreeTextQuestionCreateSchema(question="Why?")],
            llm_guidelines="guidelines",
        )


def test_create_schema_allows_auto_eval_without_free_text_when_llm_disabled(settings: object) -> None:
    """Test that QuestionnaireCreateSchema allows AUTOMATIC mode without free-text questions when LLM is disabled."""
    settings.FEATURE_LLM_EVALUATION = False  # type: ignore[attr-defined]
    schema = QuestionnaireCreateSchema(
        name="Test",
        min_score=Decimal(0),
        evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC,
    )
    assert schema.evaluation_mode == Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC


def test_create_schema_allows_manual_eval_with_free_text_when_llm_disabled(settings: object) -> None:
    """Test that QuestionnaireCreateSchema allows MANUAL mode with free-text questions when LLM is disabled."""
    settings.FEATURE_LLM_EVALUATION = False  # type: ignore[attr-defined]
    schema = QuestionnaireCreateSchema(
        name="Test",
        min_score=Decimal(0),
        evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.MANUAL,
        freetextquestion_questions=[FreeTextQuestionCreateSchema(question="Why?")],
    )
    assert schema.evaluation_mode == Questionnaire.QuestionnaireEvaluationMode.MANUAL


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("P1D", timedelta(days=1)),
        ("PT12H", timedelta(hours=12)),
        ("86400", timedelta(days=1)),
        (" P1D ", timedelta(days=1)),
        (86400, timedelta(days=1)),
        (None, None),
    ],
)
def test_create_schema_can_retake_after_takes_iso_or_seconds(
    value: str | int | None, expected: timedelta | None
) -> None:
    """``can_retake_after`` advertises a duration string, so the create route parses ISO 8601 as well as seconds."""
    raw = {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": value}
    schema = QuestionnaireCreateSchema.model_validate(raw)
    assert schema.can_retake_after == expected


@pytest.mark.parametrize("bad", ["one day", "\u0663"])
def test_create_schema_rejects_a_malformed_duration(bad: str) -> None:
    with pytest.raises(ValidationError):
        QuestionnaireCreateSchema.model_validate(
            {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": bad}
        )


@pytest.mark.parametrize("value", [-86400, "-86400", "-P1D", "-PT1H"])
def test_input_schemas_reject_a_negative_can_retake_after(value: str | int) -> None:
    """Create and org-questionnaire update refuse a negative cooldown: int, numeric string, ISO string (#1791)."""
    raw = {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": value}
    with pytest.raises(ValidationError, match="cannot be negative"):
        QuestionnaireCreateSchema.model_validate(raw)


@pytest.mark.parametrize("value", [-86400, "-P1D", "-PT1H"])
def test_update_schema_rejects_a_negative_can_retake_after(value: str | int) -> None:
    """The update schema parses these natively to a negative timedelta, so only the validator refuses them (#1791)."""
    with pytest.raises(ValidationError, match="cannot be negative"):
        OrganizationQuestionnaireUpdateSchema.model_validate({"can_retake_after": value})


@pytest.mark.parametrize("value", [0, "PT0S", 3600, None])
def test_update_schema_accepts_zero_positive_and_null_can_retake_after(value: str | int | None) -> None:
    OrganizationQuestionnaireUpdateSchema.model_validate({"can_retake_after": value})


@pytest.mark.parametrize("value", [0, "0", "PT0S", 3600, None])
def test_create_schema_accepts_zero_positive_and_null_can_retake_after(value: str | int | None) -> None:
    raw = {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": value}
    QuestionnaireCreateSchema.model_validate(raw)


@pytest.mark.parametrize("value", [{}, [], 1.5, True])
def test_create_schema_can_retake_after_rejects_non_duration_types(value: object) -> None:
    """A non-number, non-string cooldown is a validation error, not a TypeError 500 (#1930)."""
    raw = {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": value}
    with pytest.raises(ValidationError):
        QuestionnaireCreateSchema.model_validate(raw)


@pytest.mark.parametrize("value", [2**63, str(2**63), 10**14, -(10**14)])
def test_create_schema_can_retake_after_refuses_durations_too_large_to_store(value: int | str) -> None:
    """A duration that does not fit a timedelta is a validation error, not an OverflowError 500 (#1999)."""
    raw = {"name": "Test", "min_score": 0, "evaluation_mode": "manual", "can_retake_after": value}
    with pytest.raises(ValidationError):
        QuestionnaireCreateSchema.model_validate(raw)
