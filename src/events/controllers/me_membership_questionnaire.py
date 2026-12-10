"""Member-facing endpoints for the questionnaire that gates joining an organization."""

import typing as t
from uuid import UUID

from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja_extra import route

from accounts.service.turnstile import verify_turnstile_request
from common.api_controller import api_controller
from common.authentication import I18nJWTAuth, ScopedJWTAuth
from common.controllers import UserAwareController
from common.schema import ErrorDetail
from common.throttling import QuestionnaireSubmissionThrottle, UserDefaultThrottle
from events.models import Organization, OrganizationQuestionnaire
from events.service import membership_questionnaire_service
from oauth.permissions import RequireScope
from questionnaires.models import QuestionnaireSubmission
from questionnaires.schema import (
    QuestionnaireSchema,
    QuestionnaireSubmissionOrEvaluationSchema,
    QuestionnaireSubmissionResponseSchema,
    QuestionnaireSubmissionSchema,
)
from questionnaires.service import SubmissionService


@api_controller(
    "/me",
    auth=ScopedJWTAuth(),
    tags=["Me - Applications"],
    throttle=UserDefaultThrottle(),
    permissions=[RequireScope("me:read")],
)
class MeMembershipQuestionnaireController(UserAwareController):
    """Fetch and submit the membership questionnaire surfaced by join eligibility."""

    def _resolve(self, slug: str, questionnaire_id: UUID) -> OrganizationQuestionnaire:
        """Resolve the membership questionnaire wrapper, 404-ing on anything unreachable.

        Org visibility mirrors ``/join-eligibility``: an invisible org is a 404
        rather than a 200 confirming its existence to slug-guessing callers.
        """
        organization = get_object_or_404(Organization.objects.for_user(self.user()), slug=slug)
        return membership_questionnaire_service.get_membership_org_questionnaire(organization, questionnaire_id)

    @route.get(
        "/organizations/{slug}/membership-questionnaire/{questionnaire_id}",
        url_name="get_membership_questionnaire",
        response=QuestionnaireSchema,
    )
    def get_membership_questionnaire(self, slug: str, questionnaire_id: UUID) -> QuestionnaireSchema:
        """Retrieve the membership questionnaire that gates joining this organization.

        The `questionnaire_id` is the one returned by `GET /me/organizations/{slug}/join-eligibility`
        (or `POST /apply`) when `next_step=submit_questionnaire`. Returns 404 unless the
        questionnaire is the org's default membership questionnaire or one of its tiers'
        overrides — unrelated org questionnaires are not reachable here.
        """
        self._resolve(slug, questionnaire_id)
        # Seed the shuffle per viewer so the order is stable across page loads (#509).
        return SubmissionService(questionnaire_id).build(shuffle_seed=f"{questionnaire_id}:{self.user().pk}")

    @route.post(
        "/organizations/{slug}/membership-questionnaire/{questionnaire_id}/submit",
        url_name="submit_membership_questionnaire",
        # ``me:read`` is a READ scope — its label promises only "See your profile, tickets,
        # RSVPs, memberships, invoices and payments". A read scope must never be the sole
        # gate on an unsafe method (a write needs a scope of its own), and no write scope
        # in the registry covers this, so the route stays session-only (R-99).
        auth=I18nJWTAuth(),
        response={200: QuestionnaireSubmissionOrEvaluationSchema, 400: ErrorDetail},
        throttle=QuestionnaireSubmissionThrottle(),
    )
    def submit_membership_questionnaire(
        self, slug: str, questionnaire_id: UUID, submission: QuestionnaireSubmissionSchema
    ) -> QuestionnaireSubmissionOrEvaluationSchema:
        """Submit answers to the organization's membership questionnaire.

        Validates that all mandatory questions are answered. A `ready` submission triggers
        automatic evaluation (LLM for free-text answers) when the questionnaire requires it;
        otherwise it awaits staff review. Returns 400 when the retake policy forbids another
        attempt (pending evaluation, already approved, cooldown not elapsed, attempts exhausted).

        Poll `GET /me/organizations/{slug}/join-eligibility` (or `GET /me/applications/{id}`)
        afterwards to advance the application; the returned submission id may also be passed to
        `POST /me/organizations/{slug}/apply` as `questionnaire_submission_id`.

        When bot protection is configured, a `ready` submission needs a valid `turnstile_token` (400
        otherwise); drafts do not.
        The token is single-use: a submit that fails any later check also spends it, so a failed submit
        needs a fresh token.
        """
        # Drafts (autosave, no evaluation) are exempt: a single-use token cannot cover repeated saves.
        if submission.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY:
            verify_turnstile_request(submission.turnstile_token, t.cast(HttpRequest, self.context.request))  # type: ignore[union-attr]
        org_questionnaire = self._resolve(slug, questionnaire_id)
        db_submission = membership_questionnaire_service.submit_membership_questionnaire(
            user=self.user(),
            org_questionnaire=org_questionnaire,
            questionnaire_service=SubmissionService(questionnaire_id),
            submission_schema=submission,
        )
        return QuestionnaireSubmissionResponseSchema.from_orm(db_submission)
