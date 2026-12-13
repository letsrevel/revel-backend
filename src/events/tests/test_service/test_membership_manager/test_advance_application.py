"""Tests for advance_application state-advance-on-read helper."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
)
from events.service.membership_manager import MembershipApplicationIneligibleError, advance_application
from events.service.membership_manager.enums import MembershipReasonCode
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Standard")


@pytest.fixture(autouse=True)
def open_org(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save(update_fields=["visibility", "accept_membership_requests"])


def test_pending_free_with_no_gates_completes_and_creates_member(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    result, eligibility = advance_application(app)
    assert result.status == OrganizationMembershipRequest.Status.COMPLETED
    assert eligibility.allowed is True
    assert OrganizationMember.objects.filter(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMember.MembershipStatus.ACTIVE,
    ).exists()


def test_free_completion_survives_lost_member_creation_race(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A membership row committed concurrently must not 500 the free completion.

    ``(organization, user)`` is unique and ``TimeStampedModel.save`` runs
    ``full_clean``, so a row created between the gates and our INSERT surfaces as
    ``ValidationError`` — which Django's ``update_or_create`` does not absorb. A
    CANCELLED row passes ``AlreadyMemberGate``, so it stands in for the racing
    winner the completion must still revive.
    """
    existing = OrganizationMember.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMember.MembershipStatus.CANCELLED,
    )
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )

    with patch.object(
        OrganizationMember.objects,
        "update_or_create",
        side_effect=ValidationError("Organization member with this Organization and User already exists."),
    ):
        result, eligibility = advance_application(app)

    assert result.status == OrganizationMembershipRequest.Status.COMPLETED
    assert eligibility.allowed is True
    existing.refresh_from_db()
    assert existing.status == OrganizationMember.MembershipStatus.ACTIVE


def test_privileged_bypass_of_paused_guard_raises_handled_error(
    organization: Organization, tier: MembershipTier
) -> None:
    """PrivilegedAccessGate short-circuits ahead of AlreadyMemberGate — the
    completion guard must still refuse a paused owner/staff row with a HANDLED
    exception (mapped to 400 by the events exception handlers), not a bare
    ValueError that would surface as a 500.
    """
    owner = organization.owner
    OrganizationMember.objects.create(
        organization=organization,
        user=owner,
        tier=tier,
        status=OrganizationMember.MembershipStatus.PAUSED,
    )
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=owner,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    with pytest.raises(MembershipApplicationIneligibleError) as excinfo:
        advance_application(app)
    assert excinfo.value.eligibility.reason_code == MembershipReasonCode.MEMBERSHIP_PAUSED
    assert excinfo.value.eligibility.allowed is False


def test_pending_with_pending_questionnaire_stays_pending(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    q = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    oq = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=q,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    organization.default_membership_questionnaire = oq
    organization.save(update_fields=["default_membership_questionnaire"])

    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    result, _eligibility = advance_application(app)
    assert result.status == OrganizationMembershipRequest.Status.PENDING


def test_pending_after_questionnaire_approved_completes(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    q = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    oq = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=q,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    organization.default_membership_questionnaire = oq
    organization.save(update_fields=["default_membership_questionnaire"])

    submission = QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=q,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now(),
    )
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
    )

    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    result, eligibility = advance_application(app)
    assert result.status == OrganizationMembershipRequest.Status.COMPLETED
    assert eligibility.allowed is True


def test_terminal_application_does_not_advance(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.REJECTED,
    )
    result, _eligibility = advance_application(app)
    assert result.status == OrganizationMembershipRequest.Status.REJECTED


# ---- B2: only explicitly-terminal reasons auto-reject; recoverable blocks stay PENDING ----


def test_pending_with_pending_whitelist_request_stays_pending(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """WHITELIST_PENDING is a recoverable wait state — a read must NOT reject the row."""
    from unittest.mock import patch

    from events.models import Blacklist, WhitelistRequest
    from events.service.membership_manager import MembershipNextStep

    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    pending_request = WhitelistRequest(organization=organization, user=user, status=WhitelistRequest.Status.PENDING)
    with (
        patch("events.service.blacklist_service.check_user_hard_blacklisted", return_value=False),
        patch(
            "events.service.blacklist_fuzzy.get_fuzzy_blacklist_matches",
            return_value=[(Blacklist(organization=organization, first_name="Jane", last_name="Doe"), 90)],
        ),
        patch("events.service.whitelist_service.is_user_whitelisted", return_value=False),
        patch("events.service.whitelist_service.get_whitelist_request", return_value=pending_request),
    ):
        result, eligibility = advance_application(app)

    assert result.status == OrganizationMembershipRequest.Status.PENDING
    assert eligibility.allowed is False
    assert eligibility.next_step == MembershipNextStep.WAIT_FOR_WHITELIST_APPROVAL


def test_pending_with_org_made_private_stays_pending(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """ORG_NOT_VISIBLE can be temporary (org flipped private) — must not auto-reject."""
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    organization.visibility = Organization.Visibility.MEMBERS_ONLY
    organization.save(update_fields=["visibility"])

    result, eligibility = advance_application(app)

    assert result.status == OrganizationMembershipRequest.Status.PENDING
    assert eligibility.allowed is False


def test_pending_with_paused_membership_stays_pending(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """MEMBERSHIP_PAUSED is staff-recoverable — must not auto-reject the application."""
    OrganizationMember.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMember.MembershipStatus.PAUSED,
    )
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )
    result, eligibility = advance_application(app)

    assert result.status == OrganizationMembershipRequest.Status.PENDING
    assert eligibility.allowed is False


def test_pending_with_exhausted_questionnaire_attempts_rejects(
    user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """#810: the attempts cap is terminal too — the row must not linger PENDING.

    Retakes are configured and the cooldown has elapsed, so before the dedicated
    reason code this application stayed PENDING behind a SUBMIT_QUESTIONNAIRE
    verdict the user could never satisfy.
    """
    q = Questionnaire.objects.create(
        name="Q",
        status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        can_retake_after=timedelta(hours=1),
        max_attempts=1,
    )
    oq = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=q,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    organization.default_membership_questionnaire = oq
    organization.save(update_fields=["default_membership_questionnaire"])
    submission = QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=q,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now() - timedelta(days=1),
    )
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )

    result, eligibility = advance_application(app)

    assert result.status == OrganizationMembershipRequest.Status.REJECTED
    assert eligibility.reason_code == MembershipReasonCode.MEMBERSHIP_QUESTIONNAIRE_ATTEMPTS_EXHAUSTED


def test_pending_with_exhausted_questionnaire_attempts_rejects_and_notifies(
    user: RevelUser,
    organization: Organization,
    tier: MembershipTier,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A terminal questionnaire verdict (attempts exhausted) rejects the application and notifies the user."""
    from notifications.enums import NotificationType
    from notifications.signals import notification_requested

    q = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED, max_attempts=1)
    oq = OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=q,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )
    organization.default_membership_questionnaire = oq
    organization.save(update_fields=["default_membership_questionnaire"])
    submission = QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=q,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now(),
    )
    QuestionnaireEvaluation.objects.create(
        submission=submission,
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
    )
    app = OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=user,
        tier=tier,
        status=OrganizationMembershipRequest.Status.PENDING,
    )

    received: list[dict[str, object]] = []

    def _collect(sender: object, **kwargs: object) -> None:
        received.append(kwargs)

    notification_requested.connect(_collect)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            result, eligibility = advance_application(app)
    finally:
        notification_requested.disconnect(_collect)

    assert result.status == OrganizationMembershipRequest.Status.REJECTED
    assert eligibility.allowed is False
    assert any(kw.get("notification_type") == NotificationType.MEMBERSHIP_REQUEST_REJECTED for kw in received)
