"""Auto-join after an approved membership questionnaire (#1834).

``transaction=True`` module-wide: the evaluation notice and the auto-join both run in
``transaction.on_commit`` callbacks, and pytest-django rolls the wrapping transaction back, so those callbacks
would never run in a plain ``django_db`` test.
"""

import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from django.db import transaction

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    OrganizationStaff,
    SubscriptionPaymentMethod,
)
from events.models.membership import MembershipTierKind
from events.service.membership_manager import (
    MembershipApplicationIneligibleError,
    MembershipEligibility,
    MembershipEligibilityService,
)
from events.service.membership_manager.service import apply_for_membership
from notifications.enums import NotificationType
from notifications.signals import notification_requested
from questionnaires.evaluator import SubmissionEvaluator
from questionnaires.llms.llm_backends import MockEvaluator
from questionnaires.models import (
    MultipleChoiceAnswer,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import EvaluationCreateSchema
from questionnaires.service import SubmissionService
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db(transaction=True)

NT = NotificationType
EvalStatus = QuestionnaireEvaluation.QuestionnaireEvaluationStatus
Omr = OrganizationMembershipRequest.Status

EMIT = "events.service.membership_manager.service.org_events.emit_membership_request_created"


class Sent(t.NamedTuple):
    """One captured notification."""

    type: NotificationType
    user: RevelUser
    context: dict[str, t.Any]


@pytest.fixture
def sent() -> t.Iterator[list[Sent]]:
    calls: list[Sent] = []
    with mock.patch.object(
        notification_requested,
        "send",
        side_effect=lambda *a, **kw: calls.append(Sent(kw["notification_type"], kw["user"], kw.get("context", {}))),
    ):
        yield calls


def _of(sent: list[Sent], type_: NotificationType, user: RevelUser | None = None) -> list[Sent]:
    return [s for s in sent if s.type == type_ and (user is None or s.user == user)]


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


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


def test_tier_questionnaire_staff_approval_joins_user(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)
    omr = OrganizationMembershipRequest.objects.get(organization=org, user=nonmember_user)
    assert omr.status == Omr.COMPLETED
    assert omr.tier == tier
    assert omr.questionnaire_submission == submission


def test_pending_review_then_staff_approval_joins_user(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """HYBRID/MANUAL flow: the evaluation exists as PENDING_REVIEW, then staff approve it (a status transition)."""
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user, EvalStatus.PENDING_REVIEW)
    assert _member(org, nonmember_user) is None
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)


def test_resaving_an_approved_evaluation_does_not_join_again(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A save that keeps the status APPROVED (e.g. a comment edit) is not a transition: nothing is sent or joined."""
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)
    OrganizationMember.objects.filter(organization=org, user=nonmember_user).delete()
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert _member(org, nonmember_user) is None
    assert not sent


def test_default_that_is_also_one_tier_override_does_not_join_when_another_tier_uses_it(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Q is the org default and tier A's override; the General tier has no override, so it also resolves to Q."""
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save(update_fields=["default_membership_questionnaire"])
    _tier(org, "A", membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_not_joined(sent, nonmember_user, org, org.slug)


def test_org_default_questionnaire_joins_the_only_standard_tier(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save()
    standard = _general_tier(org)
    _tier(org, "Day pass", kind=MembershipTierKind.TEMPORARY)
    submission = _submission(nonmember_user, oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, standard)


def test_automatic_evaluation_joins_user(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org, evaluation_mode=Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC, min_score=75)
    tier = _tier(org, membership_questionnaire=oq)
    question = MultipleChoiceQuestion.objects.create(
        questionnaire=oq.questionnaire, question="Colour?", allow_multiple_answers=False, order=1
    )
    option = MultipleChoiceOption.objects.create(question=question, option="Blue", is_correct=True)
    submission = _submission(nonmember_user, oq)
    MultipleChoiceAnswer.objects.create(submission=submission, question=question, option=option)

    with django_capture_on_commit_callbacks(execute=True):
        evaluation = SubmissionEvaluator(submission=submission, llm_evaluator=MockEvaluator()).evaluate()

    assert evaluation.status == EvalStatus.APPROVED
    assert evaluation.automatically_evaluated is True
    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)


class _Setup(t.NamedTuple):
    oq: OrganizationQuestionnaire
    tier: MembershipTier


def _setup_active_plan(org: Organization) -> _Setup:
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Plan",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit="month",
        payment_method=SubscriptionPaymentMethod.OFFLINE,
        is_active=True,
    )
    return _Setup(oq, tier)


def _setup_default_two_standard_tiers(org: Organization) -> _Setup:
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save()
    general = _general_tier(org)
    _tier(org, "Second")
    return _Setup(oq, general)


def _setup_tier_requires_approval(org: Organization) -> _Setup:
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq, requires_membership_approval=True)
    return _Setup(oq, tier)


def _setup_org_requires_approval(org: Organization) -> _Setup:
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.default_requires_membership_approval = True
    org.save()
    return _Setup(oq, _general_tier(org))


def _setup_shared_tier_questionnaire(org: Organization) -> _Setup:
    oq = _oq(org)
    tier = _tier(org, "A", membership_questionnaire=oq)
    _tier(org, "B", membership_questionnaire=oq)
    return _Setup(oq, tier)


def _setup_blacklisted(org: Organization) -> _Setup:
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    Blacklist.objects.create(organization=org, email="c@example.com")  # the nonmember_user's email
    return _Setup(oq, tier)


NO_JOIN_SETUPS = {
    "active_plan": _setup_active_plan,
    "default_two_standard_tiers": _setup_default_two_standard_tiers,
    "tier_requires_approval": _setup_tier_requires_approval,
    "org_requires_approval": _setup_org_requires_approval,
    "shared_tier_questionnaire": _setup_shared_tier_questionnaire,
    "blacklisted": _setup_blacklisted,
}


@pytest.mark.parametrize("case", list(NO_JOIN_SETUPS))
def test_approval_that_leaves_a_choice_or_a_refusal_does_not_join(
    case: str,
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    setup = NO_JOIN_SETUPS[case](org)
    assert nonmember_user.email == "c@example.com"
    submission = _submission(nonmember_user, setup.oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_not_joined(sent, nonmember_user, org, org.slug)
    evaluation = QuestionnaireEvaluation.objects.get(submission=submission)
    assert evaluation.status == EvalStatus.APPROVED


def test_webhook_emitted_once_on_auto_join(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)

    with mock.patch(EMIT) as emit:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert emit.call_count == 1
    assert _member(org, nonmember_user) is not None


def test_webhook_not_emitted_when_precheck_refuses(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    setup = _setup_blacklisted(org)
    submission = _submission(nonmember_user, setup.oq)

    with mock.patch(EMIT) as emit:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    emit.assert_not_called()
    assert _member(org, nonmember_user) is None


def test_rejected_evaluation_does_not_join(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user, EvalStatus.REJECTED)

    assert _member(org, nonmember_user) is None
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    result = _of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)
    assert len(result) == 1
    assert result[0].context["evaluation_status"] == "REJECTED"
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)


def test_event_admission_questionnaire_does_not_join(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    # The org has its one STANDARD tier: it would be the target if the type were MEMBERSHIP.
    questionnaire = Questionnaire.objects.create(name="Admission", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    oq = OrganizationQuestionnaire.objects.create(
        organization=org,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
    )
    submission = _submission(nonmember_user, oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert _member(org, nonmember_user) is None
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)


def test_join_click_before_auto_join_callback_joins_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The user clicks Join after the approval is written but before the auto-join callback runs.

    The outer ``atomic`` holds every ``on_commit`` callback until it exits, so the Join runs first and the
    auto-join callback finds an existing member.
    """
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()  # the staff "submitted" notice

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            _staff_decide(submission, organization_owner_user)
            assert not sent  # nothing ran yet
            apply_for_membership(
                user=nonmember_user,
                organization=org,
                tier=tier,
                notes=None,
                questionnaire_submission_id=submission.pk,
            )
            assert _member(org, nonmember_user) is not None

    assert OrganizationMember.objects.filter(organization=org, user=nonmember_user).count() == 1
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, organization_owner_user)) == 1
    assert OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).count() == 1


def test_auto_join_crash_does_not_fail_evaluation_and_keeps_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)

    with mock.patch(
        "events.service.membership_manager.auto_join.apply_for_membership", side_effect=RuntimeError("boom")
    ) as join:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    join.assert_called_once()
    assert QuestionnaireEvaluation.objects.get(submission=submission).status == EvalStatus.APPROVED
    assert _member(org, nonmember_user) is None
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)


def test_already_active_member_reapproved_gets_no_second_notices(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )
    sent.clear()
    submission = _submission(nonmember_user, oq)

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert OrganizationMember.objects.filter(organization=org, user=nonmember_user).count() == 1
    assert not _of(sent, NT.MEMBERSHIP_GRANTED)
    assert not _of(sent, NT.MEMBERSHIP_JOINED)
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()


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


@pytest.mark.parametrize("role", ["owner", "staff"])
@pytest.mark.parametrize(
    "member_status",
    [
        OrganizationMember.MembershipStatus.ACTIVE,
        OrganizationMember.MembershipStatus.PAUSED,
        OrganizationMember.MembershipStatus.BANNED,
    ],
)
def test_privileged_user_holding_a_membership_is_not_auto_joined(
    org: Organization,
    organization_owner_user: RevelUser,
    organization_staff_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    role: str,
    member_status: OrganizationMember.MembershipStatus,
) -> None:
    """Owners and staff pass PrivilegedAccessGate before AlreadyMemberGate: a member row that is not CANCELLED
    must not get a new application row, a webhook or a status change, and keeps today's evaluation notice."""
    user = _privileged(role, org, organization_owner_user, organization_staff_user)
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    OrganizationMember.objects.create(organization=org, user=user, tier=tier, status=member_status)
    submission = _submission(user, oq)
    sent.clear()

    with mock.patch(EMIT) as emit:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_held_not_joined(sent, emit, org, user)
    assert OrganizationMember.objects.get(organization=org, user=user).status == member_status


@pytest.mark.parametrize("role", ["owner", "staff"])
def test_privileged_user_with_open_subscription_is_not_auto_joined(
    org: Organization,
    organization_owner_user: RevelUser,
    organization_staff_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    role: str,
) -> None:
    """An open subscription on another tier (no member row) also blocks the auto-join for owners and staff."""
    user = _privileged(role, org, organization_owner_user, organization_staff_user)
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    paid = _tier(org, "Paid")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=paid,
        name="Plan",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit="month",
        payment_method=SubscriptionPaymentMethod.OFFLINE,
        is_active=True,
    )
    MembershipSubscription.objects.create(
        user=user, plan=plan, organization=org, status=MembershipSubscription.SubscriptionStatus.ACTIVE
    )
    submission = _submission(user, oq)
    sent.clear()

    with mock.patch(EMIT) as emit:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_held_not_joined(sent, emit, org, user)
    assert not OrganizationMember.objects.filter(
        organization=org, user=user, status=OrganizationMember.MembershipStatus.ACTIVE
    ).exists()


def test_default_questionnaire_does_not_join_when_another_tier_has_its_own(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Spec: the org default fixes the tier only when the org has exactly one STANDARD tier."""
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save(update_fields=["default_membership_questionnaire"])
    _tier(org, "Premium", membership_questionnaire=_oq(org, "Premium form"))
    submission = _submission(nonmember_user, oq)
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_not_joined(sent, nonmember_user, org, org.slug)


@pytest.mark.parametrize("own_form", ["default", "other"])
def test_default_questionnaire_with_the_only_tier_overriding(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    own_form: str,
) -> None:
    """The org's one STANDARD tier names a form of its own: the default itself joins, another form does not."""
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save(update_fields=["default_membership_questionnaire"])
    tier = _general_tier(org)
    tier.membership_questionnaire = oq if own_form == "default" else _oq(org, "Other form")
    tier.save(update_fields=["membership_questionnaire"])
    submission = _submission(nonmember_user, oq)
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    if own_form == "default":
        _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)
    else:
        _assert_not_joined(sent, nonmember_user, org, org.slug)


def test_tier_override_equal_to_default_joins_when_no_tier_inherits_the_default(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """Default Q; VIP overrides to Q; General overrides to Q2: only VIP resolves to Q, so the tier is fixed."""
    oq = _oq(org)
    org.default_membership_questionnaire = oq
    org.save(update_fields=["default_membership_questionnaire"])
    general = _general_tier(org)
    general.membership_questionnaire = _oq(org, "General form")
    general.save(update_fields=["membership_questionnaire"])
    vip = _tier(org, "VIP", membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, vip)


@pytest.mark.parametrize(
    "member_status",
    [
        OrganizationMember.MembershipStatus.PAUSED,
        OrganizationMember.MembershipStatus.BANNED,
        OrganizationMember.MembershipStatus.AWAITING_PAYMENT,
    ],
)
def test_regular_user_holding_a_member_row_is_not_auto_joined(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    member_status: OrganizationMember.MembershipStatus,
) -> None:
    """A held row is never changed by an unprompted join.

    AWAITING_PAYMENT with no open subscription is the case only the held-row check refuses (the gates allow it).
    PAUSED and BANNED pin existing behaviour: the gates already refuse them.
    """
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=_tier(org, "Other"), status=member_status
    )
    submission = _submission(nonmember_user, oq)
    sent.clear()

    with mock.patch(EMIT) as emit:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_held_not_joined(sent, emit, org, nonmember_user)
    member = OrganizationMember.objects.get(organization=org, user=nonmember_user)
    assert member.status == member_status
    assert member.tier != tier


REQUEST_CREATED = "membership.request_created"


@pytest.fixture
def webhooks_on(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True


def _request_events(org: Organization) -> int:
    return OutboundEvent.objects.filter(organization=org, type=REQUEST_CREATED).count()


def test_join_click_between_precheck_and_apply_leaves_one_request_and_one_webhook(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """The user's own Join commits after the auto-join pre-check: the auto-join's extra row and webhook roll back."""
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    class _JoinWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            # The Join button, committed on its own (the callback runs in autocommit).
            apply_for_membership(
                user=nonmember_user, organization=org, tier=tier, notes=None, questionnaire_submission_id=submission.pk
            )
            return verdict

    with mock.patch("events.service.membership_manager.auto_join.MembershipEligibilityService", _JoinWhileChecking):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).count() == 1
    assert _request_events(org) == 1
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1  # from the user's own Join
    # The auto-join cannot tell whether the race winner sent a welcome, so it keeps the result notice.
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
    assert len(_of(sent, NT.MEMBERSHIP_JOINED, organization_owner_user)) == 1


def test_join_clicked_before_approval_completes_the_pending_request(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """Common flow: Join while the questionnaire waits for review leaves a PENDING request; approval completes it."""
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    with django_capture_on_commit_callbacks(execute=True):
        pending, _verdict = apply_for_membership(
            user=nonmember_user, organization=org, tier=tier, notes=None, questionnaire_submission_id=submission.pk
        )
    assert pending.status == Omr.PENDING
    assert _request_events(org) == 1
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert _request_events(org) == 1  # no second membership.request_created
    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)
    request = OrganizationMembershipRequest.objects.get(organization=org, user=nonmember_user)
    assert request.pk == pending.pk
    assert request.status == Omr.COMPLETED
    assert request.questionnaire_submission_id == submission.pk


def test_refusal_inside_the_join_rolls_back_request_and_webhook(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """A refusal raised after the request row was written leaves no row and no webhook; the result notice still goes."""
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()
    refusal = MembershipApplicationIneligibleError(
        "refused", MembershipEligibility(allowed=False, organization_id=org.pk)
    )

    with mock.patch(
        "events.service.membership_manager.service._complete_free_application", side_effect=refusal
    ) as complete:
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    complete.assert_called_once()
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    assert _member(org, nonmember_user) is None
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1


def test_join_that_does_not_complete_leaves_no_request_webhook_or_staff_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """Staff close membership requests after the pre-check: the second gate run leaves the row PENDING (no raise).

    The auto-join must roll back the row, its webhook and the staff "request created" notice, and keep the result.
    """
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    class _CloseRequestsWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            Organization.objects.filter(pk=org.pk).update(accept_membership_requests=False)
            return verdict

    with mock.patch(
        "events.service.membership_manager.auto_join.MembershipEligibilityService", _CloseRequestsWhileChecking
    ):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)
    assert _member(org, nonmember_user) is None
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1


def test_join_that_does_not_complete_leaves_an_earlier_pending_request_as_it_was(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """Join first (PENDING row), then requests close during the auto-join window: the user's row is kept unchanged."""
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    with django_capture_on_commit_callbacks(execute=True):
        pending, _verdict = apply_for_membership(
            user=nonmember_user, organization=org, tier=tier, notes=None, questionnaire_submission_id=submission.pk
        )
    sent.clear()

    class _CloseRequestsWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            Organization.objects.filter(pk=org.pk).update(accept_membership_requests=False)
            return verdict

    with mock.patch(
        "events.service.membership_manager.auto_join.MembershipEligibilityService", _CloseRequestsWhileChecking
    ):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    request = OrganizationMembershipRequest.objects.get(organization=org, user=nonmember_user)
    assert request.pk == pending.pk
    assert request.status == Omr.PENDING
    assert request.questionnaire_submission_id == submission.pk
    assert _request_events(org) == 1  # only the user's own Join
    assert _member(org, nonmember_user) is None
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1


def test_join_at_another_tier_meanwhile_keeps_the_result_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """The user joins another tier after the pre-check: no auto-join row survives and the result notice still goes."""
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    other = _tier(org, "Other")
    submission = _submission(nonmember_user, oq)
    sent.clear()

    class _JoinOtherTierWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            OrganizationMember.objects.create(
                organization=org, user=nonmember_user, tier=other, status=OrganizationMember.MembershipStatus.ACTIVE
            )
            return verdict

    with mock.patch(
        "events.service.membership_manager.auto_join.MembershipEligibilityService", _JoinOtherTierWhileChecking
    ):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    member = _member(org, nonmember_user)
    assert member is not None and member.tier == other
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
    assert not _of(sent, NT.MEMBERSHIP_REQUEST_CREATED)
    assert len(_of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)) == 1  # the other tier's own welcome, none from us


def test_tier_override_without_approval_wins_over_org_default(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The org requires approval, but the tier explicitly does not: the resolved policy (as for Join) lets it join."""
    org.default_requires_membership_approval = True
    org.save(update_fields=["default_requires_membership_approval"])
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq, requires_membership_approval=False)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    _assert_joined_once(sent, nonmember_user, organization_owner_user, org, tier)


def test_staff_reactivation_during_the_window_keeps_the_result_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """Staff reactivate the user's CANCELLED row at this tier after the pre-check: that update sends no welcome."""
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    member = OrganizationMember.objects.create(
        organization=org, user=nonmember_user, tier=tier, status=OrganizationMember.MembershipStatus.CANCELLED
    )
    submission = _submission(nonmember_user, oq)
    sent.clear()

    class _ReactivateWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            member.status = OrganizationMember.MembershipStatus.ACTIVE
            member.save(update_fields=["status"])
            return verdict

    with mock.patch(
        "events.service.membership_manager.auto_join.MembershipEligibilityService", _ReactivateWhileChecking
    ):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    assert not _of(sent, NT.MEMBERSHIP_GRANTED, nonmember_user)
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1


def test_row_held_for_payment_during_the_window_is_not_taken_over(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """Another path holds a member row for payment after the pre-check: the auto-join leaves it and keeps the notice."""
    oq = _oq(org)
    _tier(org, membership_questionnaire=oq)
    paid = _tier(org, "Paid")
    submission = _submission(nonmember_user, oq)
    sent.clear()

    class _HoldWhileChecking(MembershipEligibilityService):
        def check_eligibility(self) -> MembershipEligibility:
            verdict = super().check_eligibility()
            OrganizationMember.objects.create(
                organization=org,
                user=nonmember_user,
                tier=paid,
                status=OrganizationMember.MembershipStatus.AWAITING_PAYMENT,
            )
            return verdict

    with mock.patch("events.service.membership_manager.auto_join.MembershipEligibilityService", _HoldWhileChecking):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    member = _member(org, nonmember_user)
    assert member is not None
    assert (member.status, member.tier) == (OrganizationMember.MembershipStatus.AWAITING_PAYMENT, paid)
    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
