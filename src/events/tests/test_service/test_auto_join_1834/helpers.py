"""Helpers for the #1834 auto-join tests."""

import typing as t
from unittest import mock

from accounts.models import RevelUser
from events.models import (
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    OrganizationStaff,
)
from notifications.enums import NotificationType
from questionnaires.models import (
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import EvaluationCreateSchema
from questionnaires.service import SubmissionService
from webhooks.models import OutboundEvent

NT = NotificationType


EvalStatus = QuestionnaireEvaluation.QuestionnaireEvaluationStatus


Omr = OrganizationMembershipRequest.Status


EMIT = "events.service.membership_manager.service.org_events.emit_membership_request_created"


class Sent(t.NamedTuple):
    """One captured notification."""

    type: NotificationType
    user: RevelUser
    context: dict[str, t.Any]


def _of(sent: list[Sent], type_: NotificationType, user: RevelUser | None = None) -> list[Sent]:
    return [s for s in sent if s.type == type_ and (user is None or s.user == user)]


def _oq(org: Organization, name: str = "Join form", **kw: t.Any) -> OrganizationQuestionnaire:
    questionnaire = Questionnaire.objects.create(name=name, status=Questionnaire.QuestionnaireStatus.PUBLISHED, **kw)
    return OrganizationQuestionnaire.objects.create(
        organization=org,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
    )


def _tier(org: Organization, name: str = "Free", **kw: t.Any) -> MembershipTier:
    return MembershipTier.objects.create(organization=org, name=name, **kw)


def _general_tier(org: Organization) -> MembershipTier:
    """The "General membership" tier every new organization gets from a signal: the org's only STANDARD tier."""
    return MembershipTier.objects.standard().get(organization=org)


def _submission(user: RevelUser, oq: OrganizationQuestionnaire) -> QuestionnaireSubmission:
    return QuestionnaireSubmission.objects.create(
        user=user,
        questionnaire=oq.questionnaire,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )


def _staff_decide(
    submission: QuestionnaireSubmission,
    staff: RevelUser,
    status: QuestionnaireEvaluation.QuestionnaireEvaluationStatus = EvalStatus.APPROVED,
) -> QuestionnaireEvaluation:
    payload = EvaluationCreateSchema(status=status, score=None, comments="ok")
    return SubmissionService(submission.questionnaire_id).evaluate_submission(submission.id, payload, staff)


def _approve(
    capture: t.Any,
    submission: QuestionnaireSubmission,
    staff: RevelUser,
    status: QuestionnaireEvaluation.QuestionnaireEvaluationStatus = EvalStatus.APPROVED,
) -> None:
    with capture(execute=True):
        _staff_decide(submission, staff, status)


def _member(org: Organization, user: RevelUser) -> OrganizationMember | None:
    return OrganizationMember.objects.filter(organization=org, user=user).first()


def _assert_joined_once(
    sent: list[Sent], user: RevelUser, owner: RevelUser, org: Organization, tier: MembershipTier
) -> None:
    member = _member(org, user)
    assert member is not None
    assert member.status == OrganizationMember.MembershipStatus.ACTIVE
    assert member.tier == tier
    assert [s.type for s in sent if s.user == user] == [NT.MEMBERSHIP_GRANTED]
    assert not _of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT)
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, owner)) == 1


def _assert_not_joined(sent: list[Sent], user: RevelUser, org: Organization, org_slug: str) -> None:
    assert _member(org, user) is None
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=user).exists()
    result = _of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, user)
    assert len(result) == 1
    assert result[0].context["membership_url"].endswith(f"/org/{org_slug}/membership")
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)
    assert not _of(sent, NT.MEMBERSHIP_JOINED)


def _privileged(role: str, org: Organization, owner: RevelUser, staff: RevelUser) -> RevelUser:
    if role == "owner":
        return owner
    OrganizationStaff.objects.create(organization=org, user=staff)
    return staff


def _assert_held_not_joined(sent: list[Sent], emit: mock.MagicMock, org: Organization, user: RevelUser) -> None:
    emit.assert_not_called()
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=user).exists()
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)


REQUEST_CREATED = "membership.request_created"


def _request_events(org: Organization) -> int:
    return OutboundEvent.objects.filter(organization=org, type=REQUEST_CREATED).count()
