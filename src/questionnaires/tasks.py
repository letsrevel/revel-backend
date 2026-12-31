from uuid import UUID

import structlog
from celery import shared_task

from common.exception_logging import error_summary, traceback_without_text

from .evaluator import SubmissionEvaluator
from .exceptions import SubmissionDeletedError, SubmissionInDraftError
from .models import QuestionnaireSubmission

logger = structlog.get_logger(__name__)


@shared_task(name="questionnaires.tasks.evaluate_questionnaire_submission")
def evaluate_questionnaire_submission(questionnaire_submission_id: str) -> UUID | None:
    """Evaluate a questionnaire submission automatically. A deleted submission gives None."""
    logger.info("questionnaire_evaluation_task_started", submission_id=questionnaire_submission_id)
    submission = QuestionnaireSubmission.objects.filter(id=questionnaire_submission_id).first()
    if submission is None or submission.answers_deleted:
        logger.info("questionnaire_evaluation_task_skipped_deleted", submission_id=questionnaire_submission_id)
        return None
    if submission.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT:
        logger.warning("questionnaire_evaluation_task_draft_error", submission_id=questionnaire_submission_id)
        raise SubmissionInDraftError("Submission is still in draft.")
    try:
        evaluator = SubmissionEvaluator(submission)
        result = evaluator.evaluate()
        logger.info(
            "questionnaire_evaluation_task_completed",
            submission_id=questionnaire_submission_id,
            evaluation_id=str(result.id),
        )
        return result.id
    except SubmissionDeletedError:
        logger.info("questionnaire_evaluation_task_skipped_deleted", submission_id=questionnaire_submission_id)
        return None
    except Exception as e:
        logger.error(
            "questionnaire_evaluation_task_failed",
            submission_id=questionnaire_submission_id,
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        raise
