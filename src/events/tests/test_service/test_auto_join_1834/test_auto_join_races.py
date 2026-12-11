"""Auto-join races and rollbacks (#1834): another grant path acts between the pre-check and the join.

``transaction=True``: every notice goes through ``transaction.on_commit``, and pytest-django rolls the
wrapping transaction back, so those callbacks would never run.
"""

import typing as t
from unittest import mock

import pytest

from accounts.models import RevelUser
from events.models import (
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
)
from events.service.membership_manager import (
    MembershipApplicationIneligibleError,
    MembershipEligibility,
    MembershipEligibilityService,
)
from events.service.membership_manager.service import apply_for_membership
from events.tests.test_service.test_auto_join_1834.helpers import (
    NT,
    Omr,
    Sent,
    _approve,
    _assert_joined_once,
    _member,
    _of,
    _oq,
    _request_events,
    _submission,
    _tier,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_join_click_between_precheck_and_apply_leaves_one_request_and_one_webhook(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """The user's own Join commits after the pre-check: the re-check in the join's transaction stops it."""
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


def test_member_at_the_gate_run_rolls_back_the_request_and_keeps_the_notice(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[Sent],
    django_capture_on_commit_callbacks: t.Any,
    webhooks_on: None,
) -> None:
    """The user is a member by the time the Join path runs its gates (after the re-check): ALREADY_MEMBER rolls back.

    The member row is written inside the join's transaction here, so the rollback also removes it; the test pins that
    the request row and its webhook never survive this branch and that the result notice goes out.
    """
    oq = _oq(org)
    tier = _tier(org, membership_questionnaire=oq)
    submission = _submission(nonmember_user, oq)
    sent.clear()

    def becomes_member(*args: t.Any, **kwargs: t.Any) -> bool:
        OrganizationMember.objects.create(
            organization=org, user=nonmember_user, tier=tier, status=OrganizationMember.MembershipStatus.ACTIVE
        )
        return False

    with mock.patch("events.service.membership_manager.auto_join._holds_membership", side_effect=becomes_member):
        _approve(django_capture_on_commit_callbacks, submission, organization_owner_user)

    assert not OrganizationMembershipRequest.objects.filter(organization=org, user=nonmember_user).exists()
    assert _request_events(org) == 0
    assert len(_of(sent, NT.QUESTIONNAIRE_EVALUATION_RESULT, nonmember_user)) == 1
