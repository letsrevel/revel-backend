"""Evaluation of admission questionnaires against a user's submissions.

Shared by the event eligibility gate and the series pass purchase check, so both
apply the same missing / pending review / failed verdicts.
"""

import typing as t
import uuid

from django.utils.translation import gettext as _

from events.models import OrganizationQuestionnaire
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission
from questionnaires.utils.retake_policy import RetakeVerdict, approval_is_stale, evaluate_retake_policy

from .enums import NextStep, Reasons
from .types import EventUserEligibility


def is_missing_or_expired(
    org_questionnaire: OrganizationQuestionnaire,
    submissions: list[QuestionnaireSubmission] | None,
) -> bool:
    """Whether the user still has to submit this questionnaire: none, not READY, or an expired approval.

    Shared by ``QuestionnaireRequirementCheck`` and the application deadline gate, so both
    read ``max_submission_age`` the same way. ``submissions`` is newest first.
    """
    if not submissions or submissions[0].status != QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY:
        return True
    if not org_questionnaire.requires_evaluation:
        return False
    evaluation: QuestionnaireEvaluation | None = getattr(submissions[0], "evaluation", None)
    if evaluation is None or evaluation.status != QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED:
        return False  # Pending review and rejections have their own verdicts
    return approval_is_stale(org_questionnaire.max_submission_age, evaluation.updated_at)


def is_retake_open(
    org_questionnaire: OrganizationQuestionnaire,
    submissions: list[QuestionnaireSubmission] | None,
) -> bool:
    """Whether the newest submission is REJECTED and the retake policy lets the user submit again now."""
    if not org_questionnaire.requires_evaluation or not submissions:
        return False
    evaluation: QuestionnaireEvaluation | None = getattr(submissions[0], "evaluation", None)
    if evaluation is None or evaluation.status != QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED:
        return False
    assert submissions[0].submitted_at is not None  # Submissions with evaluations always have submitted_at
    decision = evaluate_retake_policy(
        org_questionnaire.questionnaire, last_submitted_at=submissions[0].submitted_at, attempts=len(submissions)
    )
    return decision.verdict is RetakeVerdict.RETAKE_NOW


class QuestionnaireRequirementCheck:
    """Evaluate admission questionnaires against a user's submissions: missing, then pending review, then failed."""

    def __init__(
        self,
        event_id: uuid.UUID,
        questionnaires: list[OrganizationQuestionnaire],
        submissions_for: t.Callable[[OrganizationQuestionnaire], list[QuestionnaireSubmission] | None],
    ) -> None:
        """Initialize the check.

        Args:
            event_id: The event the resulting verdict is reported against.
            questionnaires: The applicable questionnaires (already filtered for exemptions).
            submissions_for: Returns the user's submissions for a questionnaire, newest first, or None.
        """
        self.event_id = event_id
        self.questionnaires = questionnaires
        self.submissions_for = submissions_for

    def check(self) -> EventUserEligibility | None:
        """Return the first failing verdict (missing, pending review, failed), or None if all is in order."""
        if missing := self._check_missing_questionnaires():
            return missing
        if pending_review := self._check_pending_review():
            return pending_review
        if failed := self._check_failed():
            return failed
        return None

    def _check_retake_eligibility(
        self,
        questionnaire: Questionnaire,
        submissions: list[QuestionnaireSubmission],
        questionnaires_missing: list[uuid.UUID],
        failed_questionnaires: list[uuid.UUID],
    ) -> EventUserEligibility | None:
        """Apply the retake policy to a rejected questionnaire. Mutates both id lists."""
        submission = submissions[0]
        assert submission.submitted_at is not None  # Submissions with evaluations always have submitted_at
        decision = evaluate_retake_policy(
            questionnaire,
            last_submitted_at=submission.submitted_at,
            attempts=len(submissions),
        )
        if decision.verdict is RetakeVerdict.ATTEMPTS_EXHAUSTED:
            failed_questionnaires.append(questionnaire.id)
            return None
        if decision.verdict is RetakeVerdict.RETAKE_NOW:
            questionnaires_missing.append(questionnaire.id)
            return None
        return EventUserEligibility(
            allowed=False,
            reason=_(Reasons.QUESTIONNAIRE_FAILED),
            reason_code=Reasons.QUESTIONNAIRE_FAILED.code,
            event_id=self.event_id,
            next_step=NextStep.WAIT_TO_RETAKE_QUESTIONNAIRE,
            retry_on=decision.retry_on,
        )

    def _check_missing_questionnaires(self) -> EventUserEligibility | None:
        questionnaires_missing = []
        for org_questionnaire in self.questionnaires:
            # Look up the submission in our O(1) map. No database query.
            if is_missing_or_expired(org_questionnaire, self.submissions_for(org_questionnaire)):
                questionnaires_missing.append(org_questionnaire.questionnaire_id)

        if questionnaires_missing:
            return EventUserEligibility(
                allowed=False,
                event_id=self.event_id,
                reason=_(Reasons.QUESTIONNAIRE_MISSING),
                reason_code=Reasons.QUESTIONNAIRE_MISSING.code,
                next_step=NextStep.COMPLETE_QUESTIONNAIRE,
                questionnaires_missing=questionnaires_missing,
            )
        return None

    def _check_pending_review(self) -> EventUserEligibility | None:
        questionnaires_pending_review = []
        for org_questionnaire in self.questionnaires:
            if not org_questionnaire.requires_evaluation:
                continue
            # Look up the submission in our O(1) map. No database query.
            if submissions := self.submissions_for(org_questionnaire):
                evaluation = getattr(submissions[0], "evaluation", None)
                if (
                    evaluation is None
                    or evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW
                ):
                    questionnaires_pending_review.append(org_questionnaire.questionnaire_id)
        if questionnaires_pending_review:
            return EventUserEligibility(
                allowed=False,
                reason=_(Reasons.QUESTIONNAIRE_PENDING_REVIEW),
                reason_code=Reasons.QUESTIONNAIRE_PENDING_REVIEW.code,
                event_id=self.event_id,
                next_step=NextStep.WAIT_FOR_QUESTIONNAIRE_EVALUATION,
                questionnaires_pending_review=questionnaires_pending_review,
            )
        return None

    def _check_failed(self) -> EventUserEligibility | None:
        failed_questionnaires: list[uuid.UUID] = []
        questionnaires_missing: list[uuid.UUID] = []
        for org_questionnaire in self.questionnaires:
            if not org_questionnaire.requires_evaluation:
                continue
            # Look up the submission in our O(1) map. No database query.
            questionnaire = org_questionnaire.questionnaire
            submissions = self.submissions_for(org_questionnaire)
            # Skip if no submissions or no evaluation yet
            if not submissions or not (evaluation := getattr(submissions[0], "evaluation", None)):
                continue
            if evaluation.status != QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED:
                continue
            # At this point we have a rejected evaluation: the attempts cap and the
            # retake cooldown are both applied by the shared policy helper.
            if result := self._check_retake_eligibility(
                questionnaire, submissions, questionnaires_missing, failed_questionnaires
            ):
                return result
        if failed_questionnaires:
            return EventUserEligibility(
                allowed=False,
                reason=_(Reasons.QUESTIONNAIRE_FAILED),
                reason_code=Reasons.QUESTIONNAIRE_FAILED.code,
                event_id=self.event_id,
                questionnaires_failed=failed_questionnaires,
            )
        if questionnaires_missing:
            return EventUserEligibility(
                allowed=False,
                event_id=self.event_id,
                reason=_(Reasons.QUESTIONNAIRE_MISSING),
                reason_code=Reasons.QUESTIONNAIRE_MISSING.code,
                next_step=NextStep.COMPLETE_QUESTIONNAIRE,
                questionnaires_missing=questionnaires_missing,
            )
        return None
