"""Join paths outside the gate chain honour ``requires_full_profile`` (#1853).

Covers the legacy membership request, the organization invitation claim and the questionnaire auto-join.
"""

import pytest

from accounts.models import RevelUser
from events.exceptions import PendingMembershipRequestExistsError
from events.models import (
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationQuestionnaire,
    OrganizationStaff,
    OrganizationToken,
)
from events.service import organization_service
from events.service.membership_manager import MembershipApplicationIneligibleError
from events.service.membership_manager.auto_join import auto_join_after_approval
from events.service.membership_manager.enums import MembershipNextStep, MembershipReasonCode
from events.tests.test_service.test_auto_join_1834.helpers import _oq, _submission
from questionnaires.models import QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def full_profile_org(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.requires_full_profile = True
    organization.save(update_fields=["visibility", "accept_membership_requests", "requires_full_profile"])


def _complete_profile(user: RevelUser) -> None:
    RevelUser.objects.filter(pk=user.pk).update(
        profile_picture="profiles/test.jpg", pronouns="they/them", preferred_name="B"
    )
    user.refresh_from_db()


# ---- F: legacy create_membership_request ----


def test_legacy_request_with_incomplete_profile_raises_and_creates_no_row(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """The legacy path raises the eligibility error and stores nothing."""
    with pytest.raises(MembershipApplicationIneligibleError) as exc_info:
        organization_service.create_membership_request(organization, nonmember_user, message="hi")

    assert exc_info.value.eligibility.reason_code == MembershipReasonCode.REQUIRES_FULL_PROFILE
    assert exc_info.value.eligibility.next_step == MembershipNextStep.COMPLETE_PROFILE
    assert not OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()


def test_legacy_request_with_complete_profile_is_created(nonmember_user: RevelUser, organization: Organization) -> None:
    """A complete profile creates the PENDING row."""
    _complete_profile(nonmember_user)

    request = organization_service.create_membership_request(organization, nonmember_user, message="hi")

    assert request.status == OrganizationMembershipRequest.Status.PENDING


def test_legacy_duplicate_pending_request_keeps_the_conflict_answer(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """A tier-less PENDING row filed earlier still answers "already pending", not the profile error."""
    OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=nonmember_user,
        status=OrganizationMembershipRequest.Status.PENDING,
    )

    with pytest.raises(PendingMembershipRequestExistsError):
        organization_service.create_membership_request(organization, nonmember_user, message="again")


# ---- H: claim_invitation ----


def _token(organization: Organization, owner: RevelUser, **kwargs: object) -> OrganizationToken:
    tier = MembershipTier.objects.get(organization=organization, name="General membership")
    return OrganizationToken.objects.create(
        organization=organization, issuer=owner, membership_tier=tier, name="t", **kwargs
    )


def test_claim_open_link_with_incomplete_profile_raises_and_changes_nothing(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """An open membership link refuses an incomplete profile. No member is made and the use count stays."""
    token = _token(organization, organization_owner_user)

    with pytest.raises(MembershipApplicationIneligibleError) as exc_info:
        organization_service.claim_invitation(nonmember_user, str(token.pk))

    assert exc_info.value.eligibility.next_step == MembershipNextStep.COMPLETE_PROFILE
    assert not OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()
    token.refresh_from_db()
    assert token.uses == 0


def test_claim_open_link_with_complete_profile_works(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A complete profile joins through the open link."""
    _complete_profile(nonmember_user)
    token = _token(organization, organization_owner_user)

    result = organization_service.claim_invitation(nonmember_user, str(token.pk))

    assert result == organization
    assert OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()


def test_claim_open_link_flag_off_works_with_incomplete_profile(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """Without the flag, an empty profile joins as before."""
    organization.requires_full_profile = False
    organization.save(update_fields=["requires_full_profile"])
    token = _token(organization, organization_owner_user)

    assert organization_service.claim_invitation(nonmember_user, str(token.pk)) == organization
    assert OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()


def test_claim_staff_token_works_with_incomplete_profile(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A token that grants staff status is not gated."""
    token = _token(organization, organization_owner_user, grants_staff_status=True, grants_membership=False)

    result = organization_service.claim_invitation(nonmember_user, str(token.pk))

    assert result == organization
    assert OrganizationStaff.objects.filter(organization=organization, user=nonmember_user).exists()


def test_claim_staff_and_membership_token_works_with_incomplete_profile(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A token that grants staff status is not gated, even when it also grants membership (the default)."""
    token = _token(organization, organization_owner_user, grants_staff_status=True, grants_membership=True)

    result = organization_service.claim_invitation(nonmember_user, str(token.pk))

    assert result == organization
    assert OrganizationStaff.objects.filter(organization=organization, user=nonmember_user).exists()
    assert OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()


def test_claim_open_link_by_existing_member_keeps_old_answer(
    member_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """An existing member with an incomplete profile gets the old answer (nothing granted), not the profile error."""
    OrganizationMember.objects.create(organization=organization, user=member_user)
    token = _token(organization, organization_owner_user)

    assert organization_service.claim_invitation(member_user, str(token.pk)) is None
    token.refresh_from_db()
    assert token.uses == 0


@pytest.mark.parametrize("role", ["owner", "staff"])
def test_claim_open_link_by_owner_or_staff_works_with_incomplete_profile(
    role: str,
    nonmember_user: RevelUser,
    organization: Organization,
    organization_owner_user: RevelUser,
) -> None:
    """Owners and staff pass the gate chain at PrivilegedAccessGate; an open link does not refuse them either."""
    claimer = organization_owner_user if role == "owner" else nonmember_user
    if role == "staff":
        OrganizationStaff.objects.create(organization=organization, user=nonmember_user)
    RevelUser.objects.filter(pk=claimer.pk).update(profile_picture="", pronouns="")
    claimer.refresh_from_db()
    token = _token(organization, organization_owner_user)

    assert organization_service.claim_invitation(claimer, str(token.pk)) == organization
    assert OrganizationMember.objects.filter(organization=organization, user=claimer).exists()


def test_claim_personal_invitation_works_with_incomplete_profile(
    nonmember_user: RevelUser, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A personal invitation (staff picked the invitee) is not gated."""
    token = _token(organization, organization_owner_user, invitee=nonmember_user)

    result = organization_service.claim_invitation(nonmember_user, str(token.pk))

    assert result == organization
    assert OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()


# ---- E: auto-join after questionnaire approval ----


def _approved_submission(
    organization: Organization, user: RevelUser
) -> tuple[OrganizationQuestionnaire, QuestionnaireSubmission]:
    """One tier gated by a questionnaire, and an APPROVED submission: only the profile can stop the join."""
    oq = _oq(organization)
    MembershipTier.objects.create(organization=organization, name="Free", membership_questionnaire=oq)
    submission = _submission(user, oq)
    QuestionnaireEvaluation.objects.create(
        submission=submission, status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
    )
    return oq, submission


def test_auto_join_with_incomplete_profile_does_not_join(nonmember_user: RevelUser, organization: Organization) -> None:
    """The auto-join returns False and writes no member and no application."""
    oq, submission = _approved_submission(organization, nonmember_user)

    joined = auto_join_after_approval(submission, oq)

    assert joined is False
    assert not OrganizationMember.objects.filter(organization=organization, user=nonmember_user).exists()
    assert not OrganizationMembershipRequest.objects.filter(organization=organization, user=nonmember_user).exists()


def test_auto_join_with_complete_profile_joins(nonmember_user: RevelUser, organization: Organization) -> None:
    """The same setup joins the user once the profile is complete."""
    _complete_profile(nonmember_user)
    oq, submission = _approved_submission(organization, nonmember_user)

    joined = auto_join_after_approval(submission, oq)

    assert joined is True
    assert OrganizationMember.objects.filter(
        organization=organization, user=nonmember_user, status=OrganizationMember.MembershipStatus.ACTIVE
    ).exists()
