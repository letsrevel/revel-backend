"""Tests for admission questionnaire resubmission validation.

This validates the same logic as QuestionnaireGate but at submission time,
covering: pending evaluation, pending review, approved, rejected with retake
eligibility (max_attempts, cooldown, immediate retake), draft bypass, and
membership questionnaire exemption.
"""

import re
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, EventQuestionnaireSubmission, Organization, OrganizationQuestionnaire
from events.service import event_questionnaire_service
from questionnaires.models import (
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import MultipleChoiceSubmissionSchema, QuestionnaireSubmissionSchema
from questionnaires.service.submission_service import SubmissionService

pytestmark = pytest.mark.django_db


# --- Fixtures (eq_* fixtures are in conftest.py) ---


@pytest.fixture
def admission_org_questionnaire(
    eq_org: Organization,
    eq_questionnaire: Questionnaire,
    eq_event: Event,
) -> OrganizationQuestionnaire:
    """Admission questionnaire linked to organization and event."""
    org_q = OrganizationQuestionnaire.objects.create(
        organization=eq_org,
        questionnaire=eq_questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
    )
    org_q.events.add(eq_event)
    return org_q


class TestAdmissionResubmissionValidation:
    """Tests for admission questionnaire resubmission validation."""

    def test_first_submission_allowed(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """First admission submission should always be allowed."""
        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=admission_org_questionnaire,
            submission_schema=submission_schema,
        )

        assert result is not None
        assert EventQuestionnaireSubmission.objects.filter(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
        ).exists()

    def test_blocks_when_pending_evaluation(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should block resubmission when previous submission has no evaluation yet."""
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service.submit_event_questionnaire(
                user=eq_user,
                event=eq_event,
                questionnaire_service=eq_questionnaire_service,
                org_questionnaire=admission_org_questionnaire,
                submission_schema=submission_schema,
            )

        assert exc_info.value.status_code == 400
        assert "pending evaluation" in str(exc_info.value.message)

    def test_blocks_when_pending_review(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should block resubmission when previous submission is PENDING_REVIEW."""
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service.submit_event_questionnaire(
                user=eq_user,
                event=eq_event,
                questionnaire_service=eq_questionnaire_service,
                org_questionnaire=admission_org_questionnaire,
                submission_schema=submission_schema,
            )

        assert exc_info.value.status_code == 400
        assert "pending evaluation" in str(exc_info.value.message)

    def test_blocks_when_approved(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should block resubmission when previous submission is APPROVED."""
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service.submit_event_questionnaire(
                user=eq_user,
                event=eq_event,
                questionnaire_service=eq_questionnaire_service,
                org_questionnaire=admission_org_questionnaire,
                submission_schema=submission_schema,
            )

        assert exc_info.value.status_code == 400
        assert "already been approved" in str(exc_info.value.message)

    def test_blocks_when_max_attempts_reached(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should block resubmission when max_attempts is reached."""
        eq_questionnaire.max_attempts = 1
        eq_questionnaire.can_retake_after = timedelta(seconds=0)
        eq_questionnaire.save()

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service.submit_event_questionnaire(
                user=eq_user,
                event=eq_event,
                questionnaire_service=eq_questionnaire_service,
                org_questionnaire=admission_org_questionnaire,
                submission_schema=submission_schema,
            )

        assert exc_info.value.status_code == 400
        assert "maximum number of attempts" in str(exc_info.value.message)

    def test_blocks_when_cooldown_not_elapsed(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should block resubmission when can_retake_after cooldown hasn't elapsed."""
        eq_questionnaire.can_retake_after = timedelta(hours=1)
        eq_questionnaire.max_attempts = 0  # Unlimited
        eq_questionnaire.save()

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service.submit_event_questionnaire(
                user=eq_user,
                event=eq_event,
                questionnaire_service=eq_questionnaire_service,
                org_questionnaire=admission_org_questionnaire,
                submission_schema=submission_schema,
            )

        assert exc_info.value.status_code == 400
        assert "retry after" in str(exc_info.value.message)

    def test_allows_immediate_retake_when_can_retake_after_is_none(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should allow immediate retake when can_retake_after is None (no cooldown)."""
        eq_questionnaire.can_retake_after = None
        eq_questionnaire.max_attempts = 0  # Unlimited
        eq_questionnaire.save()

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=admission_org_questionnaire,
            submission_schema=submission_schema,
        )

        assert result is not None
        assert (
            EventQuestionnaireSubmission.objects.filter(
                user=eq_user,
                event=eq_event,
                questionnaire=admission_org_questionnaire.questionnaire,
            ).count()
            == 2
        )

    def test_allows_immediate_retake_when_can_retake_after_is_zero(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should allow immediate retake when can_retake_after is zero duration."""
        eq_questionnaire.can_retake_after = timedelta(0)
        eq_questionnaire.max_attempts = 0  # Unlimited
        eq_questionnaire.save()

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=admission_org_questionnaire,
            submission_schema=submission_schema,
        )

        assert result is not None
        assert (
            EventQuestionnaireSubmission.objects.filter(
                user=eq_user,
                event=eq_event,
                questionnaire=admission_org_questionnaire.questionnaire,
            ).count()
            == 2
        )

    def test_allows_retake_when_rejected_and_eligible(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """Should allow resubmission when rejected, cooldown elapsed, and attempts remaining."""
        eq_questionnaire.can_retake_after = timedelta(seconds=0)
        eq_questionnaire.max_attempts = 0
        eq_questionnaire.save()

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now() - timedelta(hours=1),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=admission_org_questionnaire,
            submission_schema=submission_schema,
        )

        assert result is not None
        assert (
            EventQuestionnaireSubmission.objects.filter(
                user=eq_user,
                event=eq_event,
                questionnaire=admission_org_questionnaire.questionnaire,
            ).count()
            == 2
        )

    def test_draft_submissions_bypass_validation(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """DRAFT submissions should bypass resubmission validation."""
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )

        draft_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=admission_org_questionnaire.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=admission_org_questionnaire,
            submission_schema=draft_schema,
        )

        assert result is not None
        assert result.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT

    def test_membership_questionnaires_not_affected(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire: Questionnaire,
        eq_org: Organization,
        eq_questionnaire_service: SubmissionService,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """MEMBERSHIP questionnaires should not have resubmission validation."""
        org_q = OrganizationQuestionnaire.objects.create(
            organization=eq_org,
            questionnaire=eq_questionnaire,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
        )
        org_q.events.add(eq_event)

        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=org_q.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=org_q.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
        )

        submission_schema = QuestionnaireSubmissionSchema(
            questionnaire_id=org_q.questionnaire_id,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=eq_mcq.id, options_id=[eq_option.id])],
        )

        result = event_questionnaire_service.submit_event_questionnaire(
            user=eq_user,
            event=eq_event,
            questionnaire_service=eq_questionnaire_service,
            org_questionnaire=org_q,
            submission_schema=submission_schema,
        )

        assert result is not None
        assert (
            EventQuestionnaireSubmission.objects.filter(
                user=eq_user,
                event=eq_event,
                questionnaire=org_q.questionnaire,
            ).count()
            == 2
        )


class TestAdmissionStaleApproval:
    """An APPROVED evaluation older than ``max_submission_age`` must be resubmittable (#956).

    The eligibility gate already reports such a submission as missing and asks the
    user to complete the questionnaire again; refusing the resubmission here would
    trap the user in an unrecoverable loop.
    """

    def test_allows_resubmission_when_approval_is_stale(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        admission_org_questionnaire: OrganizationQuestionnaire,
    ) -> None:
        admission_org_questionnaire.max_submission_age = timedelta(days=30)
        admission_org_questionnaire.save()
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now() - timedelta(days=60),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        evaluation = QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        )
        # updated_at is auto_now; push it past the age window the way the gate measures it.
        QuestionnaireEvaluation.objects.filter(pk=evaluation.pk).update(updated_at=timezone.now() - timedelta(days=60))

        event_questionnaire_service._validate_admission_resubmission(
            user=eq_user, event=eq_event, org_questionnaire=admission_org_questionnaire
        )

    def test_blocks_resubmission_when_approval_is_fresh(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        admission_org_questionnaire: OrganizationQuestionnaire,
    ) -> None:
        admission_org_questionnaire.max_submission_age = timedelta(days=30)
        admission_org_questionnaire.save()
        first_submission = QuestionnaireSubmission.objects.create(
            questionnaire=admission_org_questionnaire.questionnaire,
            user=eq_user,
            status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            submitted_at=timezone.now(),
        )
        EventQuestionnaireSubmission.objects.create(
            user=eq_user,
            event=eq_event,
            questionnaire=admission_org_questionnaire.questionnaire,
            submission=first_submission,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        QuestionnaireEvaluation.objects.create(
            submission=first_submission,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
        )

        with pytest.raises(HttpError) as exc_info:
            event_questionnaire_service._validate_admission_resubmission(
                user=eq_user, event=eq_event, org_questionnaire=admission_org_questionnaire
            )
        assert "already been approved" in str(exc_info.value.message)


_LOCK_SQL = re.compile(r"SELECT pg_advisory_xact_lock\(7314003, hashtext\(")
_SUBMISSION_TABLE = "questionnaires_questionnairesubmission"


class TestSubmissionLock:
    """The READY submit takes the per-user, per-questionnaire lock before it reads earlier submissions."""

    def _submit(
        self,
        status: QuestionnaireSubmission.QuestionnaireSubmissionStatus,
        user: RevelUser,
        event: Event,
        service: SubmissionService,
        org_questionnaire: OrganizationQuestionnaire,
        mcq: MultipleChoiceQuestion,
        option: MultipleChoiceOption,
    ) -> list[str]:
        schema = QuestionnaireSubmissionSchema(
            questionnaire_id=org_questionnaire.questionnaire_id,
            status=status,
            multiple_choice_answers=[MultipleChoiceSubmissionSchema(question_id=mcq.id, options_id=[option.id])],
        )
        with CaptureQueriesContext(connection) as captured:
            event_questionnaire_service.submit_event_questionnaire(
                user=user,
                event=event,
                questionnaire_service=service,
                org_questionnaire=org_questionnaire,
                submission_schema=schema,
            )
        return [q["sql"] for q in captured.captured_queries]

    def test_ready_submit_locks_before_reading_submissions(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        """The lock query comes before the first query that reads submissions."""
        sqls = self._submit(
            QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
            eq_user,
            eq_event,
            eq_questionnaire_service,
            admission_org_questionnaire,
            eq_mcq,
            eq_option,
        )
        lock_at = [i for i, sql in enumerate(sqls) if _LOCK_SQL.search(sql)]
        read_at = [i for i, sql in enumerate(sqls) if sql.startswith("SELECT") and _SUBMISSION_TABLE in sql]
        assert len(lock_at) == 1
        assert read_at
        assert lock_at[0] < read_at[0]

    def test_draft_submit_takes_no_lock(
        self,
        eq_user: RevelUser,
        eq_event: Event,
        eq_questionnaire_service: SubmissionService,
        admission_org_questionnaire: OrganizationQuestionnaire,
        eq_mcq: MultipleChoiceQuestion,
        eq_option: MultipleChoiceOption,
    ) -> None:
        sqls = self._submit(
            QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT,
            eq_user,
            eq_event,
            eq_questionnaire_service,
            admission_org_questionnaire,
            eq_mcq,
            eq_option,
        )
        assert not any(_LOCK_SQL.search(sql) for sql in sqls)
