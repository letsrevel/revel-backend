"""Tests for the membership FullProfileGate and ``require_full_profile_to_join`` (#1853)."""

from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import (
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
)
from events.service.membership_manager import (
    MembershipApplicationIneligibleError,
    MembershipEligibilityService,
    advance_application,
    require_full_profile_to_join,
)
from events.service.membership_manager.enums import MembershipNextStep, MembershipReasonCode, Reasons
from events.service.membership_manager.types import MembershipEligibility

pytestmark = pytest.mark.django_db

Status = OrganizationMembershipRequest.Status


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Standard")


@pytest.fixture
def other_tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Other")


@pytest.fixture(autouse=True)
def open_org(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.requires_full_profile = True
    organization.save(update_fields=["visibility", "accept_membership_requests", "requires_full_profile"])


def _complete_profile(user: RevelUser) -> None:
    """Give the user a picture, pronouns and a name. The picture is set with update() to skip image validation."""
    RevelUser.objects.filter(pk=user.pk).update(
        profile_picture="profiles/test.jpg", pronouns="they/them", preferred_name="B"
    )
    user.refresh_from_db()


def _check(user: RevelUser, organization: Organization, tier: MembershipTier) -> MembershipEligibility:
    return MembershipEligibilityService(user=user, organization=organization, tier=tier).check_eligibility()


def _apply_row(
    user: RevelUser, organization: Organization, tier: MembershipTier, status: str
) -> OrganizationMembershipRequest:
    return OrganizationMembershipRequest.objects.create(organization=organization, user=user, tier=tier, status=status)


def test_flag_off_incomplete_profile_passes(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """Without the flag, an empty profile never yields COMPLETE_PROFILE."""
    organization.requires_full_profile = False
    organization.save(update_fields=["requires_full_profile"])

    result = _check(nonmember_user, organization, tier)

    assert result.allowed is True
    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert result.missing_profile_fields is None


def test_flag_on_empty_profile_blocks_with_all_missing_fields(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """An empty profile is blocked, and the verdict lists every missing field in order."""
    result = _check(nonmember_user, organization, tier)

    assert result.allowed is False
    assert result.reason == str(Reasons.REQUIRES_FULL_PROFILE)
    assert result.reason_code == MembershipReasonCode.REQUIRES_FULL_PROFILE
    assert result.next_step == MembershipNextStep.COMPLETE_PROFILE
    assert result.missing_profile_fields == ["profile_picture", "pronouns", "name"]


@pytest.mark.parametrize(
    ("clear", "expected"),
    [
        ({"profile_picture": ""}, ["profile_picture"]),
        ({"pronouns": ""}, ["pronouns"]),
        ({"preferred_name": "", "first_name": "", "last_name": ""}, ["name"]),
    ],
)
def test_flag_on_reports_exactly_the_missing_field(
    nonmember_user: RevelUser,
    organization: Organization,
    tier: MembershipTier,
    clear: dict[str, str],
    expected: list[str],
) -> None:
    """Only the field that is missing is listed."""
    _complete_profile(nonmember_user)
    RevelUser.objects.filter(pk=nonmember_user.pk).update(**clear)
    nonmember_user.refresh_from_db()

    result = _check(nonmember_user, organization, tier)

    assert result.next_step == MembershipNextStep.COMPLETE_PROFILE
    assert result.missing_profile_fields == expected


@pytest.mark.parametrize("name_field", ["first_name", "last_name", "preferred_name"])
def test_any_single_name_field_satisfies_the_name_requirement(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier, name_field: str
) -> None:
    """One of first, last or preferred name is enough."""
    RevelUser.objects.filter(pk=nonmember_user.pk).update(
        profile_picture="profiles/test.jpg", pronouns="they/them", **{name_field: "X"}
    )
    nonmember_user.refresh_from_db()

    result = _check(nonmember_user, organization, tier)

    assert result.allowed is True
    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE


def test_flag_on_complete_profile_passes(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A complete profile is allowed."""
    _complete_profile(nonmember_user)

    result = _check(nonmember_user, organization, tier)

    assert result.allowed is True
    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE


def test_active_member_at_another_tier_is_exempt(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier, other_tier: MembershipTier
) -> None:
    """An ACTIVE member (any tier) is not blocked by the rule, even with an empty profile."""
    OrganizationMember.objects.create(
        organization=organization,
        user=nonmember_user,
        tier=other_tier,
        status=OrganizationMember.MembershipStatus.ACTIVE,
    )

    result = _check(nonmember_user, organization, tier)

    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert result.reason_code != MembershipReasonCode.REQUIRES_FULL_PROFILE


def test_active_member_buying_a_paid_plan_is_exempt(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier, other_tier: MembershipTier
) -> None:
    """A paid plan falls through AlreadyMemberGate, so the exemption itself must hold the member back from the rule."""
    OrganizationMember.objects.create(
        organization=organization,
        user=nonmember_user,
        tier=other_tier,
        status=OrganizationMember.MembershipStatus.ACTIVE,
    )
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="paid",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit="month",
        payment_method="online",
        stripe_product_id="prod_x",
        stripe_price_id="price_x",
    )

    result = MembershipEligibilityService(
        user=nonmember_user, organization=organization, tier=tier, plan=plan
    ).check_eligibility()

    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert result.reason_code != MembershipReasonCode.REQUIRES_FULL_PROFILE


@pytest.mark.parametrize("status", [Status.PENDING, Status.APPROVED])
def test_open_application_is_exempt(
    nonmember_user: RevelUser,
    organization: Organization,
    tier: MembershipTier,
    status: str,
) -> None:
    """A PENDING or APPROVED application was filed before the rule applied: not blocked."""
    _apply_row(nonmember_user, organization, tier, status)

    result = _check(nonmember_user, organization, tier)

    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert result.reason_code != MembershipReasonCode.REQUIRES_FULL_PROFILE


def test_cancelled_application_is_blocked(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A CANCELLED application gives no exemption."""
    _apply_row(nonmember_user, organization, tier, Status.CANCELLED)

    result = _check(nonmember_user, organization, tier)

    assert result.allowed is False
    assert result.next_step == MembershipNextStep.COMPLETE_PROFILE


def test_rejected_application_with_incomplete_profile_asks_for_profile_not_reapply(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """Regression: the gate sits before ApplicationStatusGate.

    Otherwise a REJECTED row would answer REAPPLY. A re-apply makes a PENDING row,
    and PENDING is exempt, so an incomplete profile would get in.
    """
    _apply_row(nonmember_user, organization, tier, Status.REJECTED)

    blocked = _check(nonmember_user, organization, tier)

    assert blocked.allowed is False
    assert blocked.reason_code == MembershipReasonCode.REQUIRES_FULL_PROFILE
    assert blocked.next_step == MembershipNextStep.COMPLETE_PROFILE

    _complete_profile(nonmember_user)
    after = _check(nonmember_user, organization, tier)

    assert after.reason_code == MembershipReasonCode.APPLICATION_REJECTED
    assert after.next_step == MembershipNextStep.REAPPLY


def test_pending_row_created_before_flag_stays_pending_and_is_not_blocked(
    nonmember_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """A PENDING row filed while the flag was off survives the flag being switched on."""
    organization.requires_full_profile = False
    organization.save(update_fields=["requires_full_profile"])
    app = _apply_row(nonmember_user, organization, tier, Status.PENDING)
    organization.requires_full_profile = True
    organization.save(update_fields=["requires_full_profile"])

    result = _check(nonmember_user, organization, tier)
    advanced, verdict = advance_application(app)

    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert verdict.next_step != MembershipNextStep.COMPLETE_PROFILE
    assert advanced.status not in {Status.REJECTED, Status.CANCELLED}


def test_owner_with_incomplete_profile_passes(
    organization_owner_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """Owners skip the gate chain at PrivilegedAccessGate."""
    result = _check(organization_owner_user, organization, tier)

    assert result.allowed is True
    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE


def test_staff_with_incomplete_profile_passes(
    organization_staff_user: RevelUser, organization: Organization, tier: MembershipTier
) -> None:
    """Staff skip the gate chain at PrivilegedAccessGate."""
    OrganizationStaff.objects.create(organization=organization, user=organization_staff_user)

    result = _check(organization_staff_user, organization, tier)

    assert result.allowed is True
    assert result.next_step != MembershipNextStep.COMPLETE_PROFILE


def test_require_full_profile_to_join_raises_with_eligibility(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """The helper raises with a COMPLETE_PROFILE eligibility when the profile is incomplete."""
    with pytest.raises(MembershipApplicationIneligibleError) as exc_info:
        require_full_profile_to_join(nonmember_user, organization)

    eligibility = exc_info.value.eligibility
    assert eligibility.allowed is False
    assert eligibility.organization_id == organization.pk
    assert eligibility.reason_code == MembershipReasonCode.REQUIRES_FULL_PROFILE
    assert eligibility.next_step == MembershipNextStep.COMPLETE_PROFILE
    assert eligibility.missing_profile_fields == ["profile_picture", "pronouns", "name"]


def test_require_full_profile_to_join_flag_off_does_not_raise(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """No flag, no check."""
    organization.requires_full_profile = False
    organization.save(update_fields=["requires_full_profile"])

    require_full_profile_to_join(nonmember_user, organization)


def test_require_full_profile_to_join_complete_profile_does_not_raise(
    nonmember_user: RevelUser, organization: Organization
) -> None:
    """A complete profile passes."""
    _complete_profile(nonmember_user)

    require_full_profile_to_join(nonmember_user, organization)
