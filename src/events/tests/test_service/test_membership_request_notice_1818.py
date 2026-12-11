"""Staff get one request notice, when an application starts to wait for their decision (#1818).

``transaction=True``: the notice goes through ``transaction.on_commit``, which pytest-django would
otherwise roll back unrun.
"""

import typing as t
from unittest import mock

import pytest
from django.db import transaction
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    WhitelistRequest,
)
from events.service import membership_questionnaire_service, organization_service, whitelist_service
from events.service.membership_manager import advance_application, apply_for_membership
from notifications.enums import NotificationType
from notifications.signals import notification_requested
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db(transaction=True)

Omr = OrganizationMembershipRequest.Status
Evaluation = QuestionnaireEvaluation.QuestionnaireEvaluationStatus


@pytest.fixture
def sent() -> t.Iterator[list[NotificationType]]:
    calls: list[NotificationType] = []
    with mock.patch.object(
        notification_requested, "send", side_effect=lambda *a, **kw: calls.append(kw["notification_type"])
    ):
        yield calls


@pytest.fixture
def org(organization: Organization, organization_owner_user: RevelUser) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


def _request_notices(sent: list[NotificationType]) -> int:
    return sent.count(NotificationType.MEMBERSHIP_REQUEST_CREATED)


def _apply(user: RevelUser, org: Organization, tier: MembershipTier | None) -> OrganizationMembershipRequest:
    application, _ = apply_for_membership(
        user=user, organization=org, tier=tier, notes=None, questionnaire_submission_id=None
    )
    return application


def _gated_tier(org: Organization, *, approval: bool) -> tuple[MembershipTier, Questionnaire]:
    questionnaire = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    oq = OrganizationQuestionnaire.objects.create(
        organization=org,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
        requires_evaluation=True,
    )
    tier = MembershipTier.objects.create(
        organization=org, name="Vetted", membership_questionnaire=oq, requires_membership_approval=approval
    )
    return tier, questionnaire


def _submit(user: RevelUser, questionnaire: Questionnaire, status: str | None) -> QuestionnaireSubmission:
    submission = QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=questionnaire,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
        submitted_at=timezone.now(),
    )
    if status is not None:
        QuestionnaireEvaluation.objects.create(submission=submission, status=status)
    return submission


def test_approval_tier_notifies_once_at_apply_and_not_again_on_reads(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    tier = MembershipTier.objects.create(organization=org, name="Gated", requires_membership_approval=True)
    application = _apply(nonmember_user, org, tier)
    assert _request_notices(sent) == 1
    assert application.staff_notified_at is not None

    for _ in range(3):
        advance_application(application)
    _apply(nonmember_user, org, tier)  # the polling idiom: a re-POST on the same row
    assert _request_notices(sent) == 1


def test_waiting_on_the_questionnaire_sends_nothing_then_one_notice_after_evaluation(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    tier, questionnaire = _gated_tier(org, approval=True)

    application = _apply(nonmember_user, org, tier)  # nothing submitted yet
    assert _request_notices(sent) == 0
    assert application.staff_notified_at is None

    submission = _submit(nonmember_user, questionnaire, Evaluation.PENDING_REVIEW)  # evaluation running
    advance_application(application)
    advance_application(application)
    assert _request_notices(sent) == 0

    QuestionnaireEvaluation.objects.filter(submission=submission).update(status=Evaluation.APPROVED)
    advance_application(application)  # the read path moves it into the staff queue
    assert _request_notices(sent) == 1

    advance_application(application)
    _apply(nonmember_user, org, tier)
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.status == Omr.PENDING
    assert application.staff_notified_at is not None


def test_questionnaire_applicant_who_submits_first_is_still_notified(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    """Someone who applies before the questionnaire is not lost: the notice comes with the passing read."""
    tier, questionnaire = _gated_tier(org, approval=True)
    application = _apply(nonmember_user, org, tier)
    _submit(nonmember_user, questionnaire, Evaluation.APPROVED)
    advance_application(application)
    assert _request_notices(sent) == 1


def test_automatic_pass_without_approval_sends_no_request_notice(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    tier, questionnaire = _gated_tier(org, approval=False)
    application = _apply(nonmember_user, org, tier)
    _submit(nonmember_user, questionnaire, Evaluation.APPROVED)
    advance_application(application)
    application.refresh_from_db()
    assert application.status == Omr.COMPLETED
    assert _request_notices(sent) == 0
    assert NotificationType.MEMBERSHIP_JOINED in sent


def test_rollback_leaves_the_marker_unset_and_sends_nothing(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    tier, questionnaire = _gated_tier(org, approval=True)
    application = _apply(nonmember_user, org, tier)
    submission = _submit(nonmember_user, questionnaire, Evaluation.PENDING_REVIEW)
    # .update() skips the post_save signal, so only the advance_application call below can send the notice.
    QuestionnaireEvaluation.objects.filter(submission=submission).update(status=Evaluation.APPROVED)

    with pytest.raises(RuntimeError), transaction.atomic():
        advance_application(application)
        raise RuntimeError("boom")

    application.refresh_from_db()
    assert application.staff_notified_at is None
    assert _request_notices(sent) == 0
    advance_application(application)  # the next read still notifies
    assert _request_notices(sent) == 1


def test_legacy_tierless_request_notifies_once_and_reads_do_not_repeat(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    application = organization_service.create_membership_request(org, nonmember_user)
    assert _request_notices(sent) == 1
    advance_application(application)
    advance_application(application)
    assert _request_notices(sent) == 1


def test_reapplying_after_a_rejection_is_a_new_request_with_a_new_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    tier = MembershipTier.objects.create(organization=org, name="Gated", requires_membership_approval=True)
    first = _apply(nonmember_user, org, tier)
    organization_service.reject_membership_request(first, organization_owner_user)
    second = _apply(nonmember_user, org, tier)
    assert second.pk != first.pk
    assert _request_notices(sent) == 2


def test_evaluation_approved_in_background_notifies_staff_without_an_applicant_read(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    """The evaluation finishes later (task or staff review); nobody reads the application again."""
    tier, questionnaire = _gated_tier(org, approval=True)
    application = _apply(nonmember_user, org, tier)
    submission = _submit(nonmember_user, questionnaire, Evaluation.PENDING_REVIEW)
    assert _request_notices(sent) == 0

    evaluation = QuestionnaireEvaluation.objects.get(submission=submission)
    evaluation.status = Evaluation.APPROVED
    evaluation.save()  # fires the post_save signal, as the evaluator and the staff review do

    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None

    advance_application(application)
    assert _request_notices(sent) == 1


def test_whitelist_approval_notifies_staff_without_an_applicant_read(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """An application that waited on a whitelist decision reaches the staff queue once staff approve it."""
    nonmember_user.first_name, nonmember_user.last_name = "John", "Doe"
    nonmember_user.save()
    Blacklist.objects.create(organization=org, first_name="John", last_name="Doe", created_by=organization_owner_user)
    tier = MembershipTier.objects.create(organization=org, name="Gated", requires_membership_approval=True)
    application = _apply(nonmember_user, org, tier)
    whitelist_request = WhitelistRequest.objects.create(organization=org, user=nonmember_user, message="me")
    assert application.status == Omr.PENDING
    assert _request_notices(sent) == 0

    whitelist_service.approve_whitelist_request(whitelist_request, organization_owner_user)

    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def test_informational_questionnaire_submitted_after_apply_notifies_staff_once(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    """No evaluation runs for an informational questionnaire, so the submit itself must advance the row."""
    tier, questionnaire = _gated_tier(org, approval=True)
    OrganizationQuestionnaire.objects.filter(questionnaire=questionnaire).update(requires_evaluation=False)
    org_questionnaire = OrganizationQuestionnaire.objects.get(questionnaire=questionnaire)
    application = _apply(nonmember_user, org, tier)
    assert _request_notices(sent) == 0

    service = mock.MagicMock()
    service.questionnaire = questionnaire
    service.submit.side_effect = lambda user, schema: _submit(user, questionnaire, None)
    schema = mock.MagicMock(status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY)
    membership_questionnaire_service.submit_membership_questionnaire(
        user=nonmember_user,
        org_questionnaire=org_questionnaire,
        questionnaire_service=service,
        submission_schema=schema,
    )

    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None

    advance_application(application)
    assert _request_notices(sent) == 1


def test_draft_informational_submission_sends_no_notice(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    """A DRAFT submission leaves the questionnaire incomplete: staff hear nothing yet."""
    tier, questionnaire = _gated_tier(org, approval=True)
    OrganizationQuestionnaire.objects.filter(questionnaire=questionnaire).update(requires_evaluation=False)
    org_questionnaire = OrganizationQuestionnaire.objects.get(questionnaire=questionnaire)
    _apply(nonmember_user, org, tier)

    service = mock.MagicMock()
    service.questionnaire = questionnaire
    service.submit.return_value = mock.MagicMock()
    schema = mock.MagicMock(status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.DRAFT)
    membership_questionnaire_service.submit_membership_questionnaire(
        user=nonmember_user,
        org_questionnaire=org_questionnaire,
        questionnaire_service=service,
        submission_schema=schema,
    )

    assert _request_notices(sent) == 0


def test_background_approval_that_completes_a_free_application_sends_one_notice(
    org: Organization, nonmember_user: RevelUser, sent: list[NotificationType]
) -> None:
    """Auto-join declines (two gated tiers), the advance completes the free row: welcome only, no result notice."""
    tier, questionnaire = _gated_tier(org, approval=False)
    oq = OrganizationQuestionnaire.objects.get(questionnaire=questionnaire)
    MembershipTier.objects.create(organization=org, name="Other", membership_questionnaire=oq)
    _apply(nonmember_user, org, tier)
    submission = _submit(nonmember_user, questionnaire, Evaluation.PENDING_REVIEW)

    evaluation = QuestionnaireEvaluation.objects.get(submission=submission)
    evaluation.status = Evaluation.APPROVED
    evaluation.save()

    assert sent.count(NotificationType.MEMBERSHIP_GRANTED) == 1
    assert sent.count(NotificationType.QUESTIONNAIRE_EVALUATION_RESULT) == 0
