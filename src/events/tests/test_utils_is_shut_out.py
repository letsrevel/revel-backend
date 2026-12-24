"""``is_shut_out``: BANNED membership or hard blacklist, per organization, never the owner."""

import pytest

from accounts.models import RevelUser
from events.models import Blacklist, Organization, OrganizationMember
from events.utils.visibility import is_shut_out

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus


@pytest.mark.parametrize("status", list(Status))
def test_only_a_banned_membership_shuts_out(
    organization: Organization, nonmember_user: RevelUser, status: OrganizationMember.MembershipStatus
) -> None:
    OrganizationMember.objects.create(organization=organization, user=nonmember_user, status=status)

    assert is_shut_out(nonmember_user, organization) is (status == Status.BANNED)


def test_a_person_with_no_row_is_not_shut_out(organization: Organization, nonmember_user: RevelUser) -> None:
    assert is_shut_out(nonmember_user, organization) is False


@pytest.mark.parametrize("by", ["account", "email"])
def test_a_blacklist_entry_shuts_out(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser, by: str
) -> None:
    match = {"user": nonmember_user} if by == "account" else {"email": nonmember_user.email.upper()}
    Blacklist.objects.create(organization=organization, created_by=organization_owner_user, **match)

    assert is_shut_out(nonmember_user, organization) is True


def test_the_owner_is_never_shut_out(organization: Organization, organization_owner_user: RevelUser) -> None:
    OrganizationMember.objects.create(organization=organization, user=organization_owner_user, status=Status.BANNED)
    Blacklist.objects.create(
        organization=organization, email=organization_owner_user.email, created_by=organization_owner_user
    )

    assert is_shut_out(organization_owner_user, organization) is False


def test_a_ban_in_another_organization_does_not_count(
    organization: Organization, nonmember_user: RevelUser, member_user: RevelUser
) -> None:
    other = Organization.objects.create(name="Other", slug="other-org", owner=member_user)
    OrganizationMember.objects.create(organization=other, user=nonmember_user, status=Status.BANNED)
    Blacklist.objects.create(organization=other, user=nonmember_user, created_by=member_user)

    assert is_shut_out(nonmember_user, other) is True
    assert is_shut_out(nonmember_user, organization) is False
