"""Join the user when a membership questionnaire approval leaves nothing to choose (#1834)."""

from __future__ import annotations

import typing as t

import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from common.exception_logging import error_summary
from events.models import (
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
)
from events.utils.membership_access import is_cancelled_status
from questionnaires.models import QuestionnaireSubmission

from .enums import MembershipNextStep
from .resolvers import resolve_requires_membership_approval
from .service import MembershipEligibilityService, apply_for_membership
from .types import MembershipApplicationIneligibleError

logger = structlog.get_logger(__name__)


class _JoinedMeanwhile(Exception):
    """Raised inside the join's transaction to roll it back when the user became a member meanwhile."""


class _NotJoined(Exception):
    """Raised inside the join's transaction to roll it back when the join did not complete."""


def _fixed_tier(org_questionnaire: OrganizationQuestionnaire) -> MembershipTier | None:
    """Return the one tier this questionnaire gates, or None when the user would still have to choose.

    A STANDARD tier is gated when its override is this questionnaire, or when it has no override and this
    questionnaire is the org default (as in ``resolve_membership_questionnaire``). The tier is fixed when exactly
    one STANDARD tier is gated. A tier gated only through the org default is fixed only when it is the org's one
    STANDARD tier. TEMPORARY tiers never count.
    """
    standard = MembershipTier.objects.standard().filter(organization_id=org_questionnaire.organization_id)
    gated = Q(membership_questionnaire=org_questionnaire)
    if org_questionnaire.organization.default_membership_questionnaire_id == org_questionnaire.pk:
        gated |= Q(membership_questionnaire__isnull=True)
    tiers = list(standard.filter(gated)[:2])
    if len(tiers) != 1:
        return None
    if tiers[0].membership_questionnaire_id is None and len(standard[:2]) != 1:
        return None
    return tiers[0]


def auto_join_after_approval(submission: QuestionnaireSubmission, org_questionnaire: OrganizationQuestionnaire) -> bool:
    """Make the submitter a member when the approval leaves nothing to choose.

    Return True only when this call joined the user, so its welcome replaces the result notice.

    Runs after the APPROVED evaluation commits. Joins only when the tier is fixed, the tier has no active
    plan, and neither the tier nor the org requires staff approval. The gate stack must then allow a plain
    free join (no next step, no reason code). Before the gates, any member row except CANCELLED, or an open
    subscription, refuses the join (owners and staff skip the gates that refuse members). A refused user
    (banned, blacklisted, paused, open subscription, already a member) gets no application row, no staff
    notice and no webhook. The join itself is :func:`apply_for_membership`, the same path as the Join button.
    """
    organization = org_questionnaire.organization
    tier = _fixed_tier(org_questionnaire)
    if tier is None:
        return False
    if MembershipSubscriptionPlan.objects.filter(tier=tier, is_active=True).exists():
        return False
    if resolve_requires_membership_approval(organization, tier):
        return False

    log = logger.bind(submission_id=str(submission.pk), organization_id=str(organization.pk), tier_id=str(tier.pk))
    service = MembershipEligibilityService(user=submission.user, organization=organization, tier=tier)
    # An unprompted join never touches a membership the user already holds: any member row except CANCELLED
    # (ACTIVE, PAUSED, BANNED, held for payment), or an open subscription, means no join. The Join button still
    # works as before. This also covers owners and staff, who pass PrivilegedAccessGate before AlreadyMemberGate.
    # _join repeats it with a fresh read inside the join's transaction, to shrink the race with other grant paths.
    if service.has_non_terminal_subscription or any(
        not is_cancelled_status(m.status) for m in service.user_memberships.values()
    ):
        log.info("membership_auto_join_skipped", reason="holds_membership")
        return False
    eligibility = service.check_eligibility()
    if not eligibility.allowed or eligibility.next_step is not None or eligibility.reason_code is not None:
        log.info("membership_auto_join_skipped", reason_code=eligibility.reason_code, next_step=eligibility.next_step)
        return False
    return _join(submission, organization, tier, log)


def _join(submission: QuestionnaireSubmission, organization: Organization, tier: MembershipTier, log: t.Any) -> bool:
    """Run the Join path in one transaction; roll it back unless it completed the membership.

    Return True only when this call completed the membership (its welcome is sent).
    """
    try:
        # Savepoint/transaction: a refusal raised after the row was created rolls the row and its webhook back.
        with transaction.atomic():
            if _holds_membership(submission, organization):
                # A grant path (their own Join, staff, a subscription) gave the user a membership after the pre-check;
                # it may have sent no welcome, so keep the result notice. Nothing is written yet.
                # ponytail: a member row written between this read and the member write (held, paused or banned) is
                # the unlocked-row race of _complete_free_application (#1845); the Join button has it too.
                log.info("membership_auto_join_skipped", reason="holds_membership")
                return False
            application, verdict = apply_for_membership(
                user=submission.user,
                organization=organization,
                tier=tier,
                notes=None,
                questionnaire_submission_id=submission.pk,
            )
            if verdict.next_step == MembershipNextStep.ALREADY_MEMBER:
                # The user became a member after the pre-check (their own Join, a poll, staff). Roll back this
                # second request row and its webhook.
                raise _JoinedMeanwhile
            if application.status != OrganizationMembershipRequest.Status.COMPLETED:
                # Something changed after the pre-check (e.g. requests closed): undo the row, its webhook and the
                # staff notice, so the user stays approved and not joined, as before #1834.
                raise _NotJoined
    except _JoinedMeanwhile:
        # Someone else made the user a member meanwhile (their own Join, a poll, staff). We cannot tell whether that
        # path sent a welcome (a staff reactivation does not), so keep the result notice: never leave the user silent.
        log.info("membership_auto_join_skipped", reason="joined_meanwhile")
        return False
    except _NotJoined:
        log.info("membership_auto_join_skipped", reason="not_completed")
        return False
    except (MembershipApplicationIneligibleError, ValidationError) as exc:
        log.info("membership_auto_join_refused", error=error_summary(exc))
        return False
    log.info("membership_auto_join_done", application_id=str(application.pk))
    return True


def _holds_membership(submission: QuestionnaireSubmission, organization: Organization) -> bool:
    """Fresh read: the user has a member row other than CANCELLED, or an open subscription, in the organization."""
    statuses = OrganizationMember.objects.filter(organization=organization, user=submission.user).values_list(
        "status", flat=True
    )
    if any(not is_cancelled_status(status) for status in statuses):
        return True
    return (
        MembershipSubscription.objects.filter(organization=organization, user=submission.user)
        .exclude(status__in=MembershipSubscription.TERMINAL_STATUSES)
        .exists()
    )
