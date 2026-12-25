"""A ban of a staff member with an OAuth app token: the same answer on the member page and in the blacklist."""

import typing as t

import pytest
from django.test.client import Client

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Organization, OrganizationMember, OrganizationStaff
from events.tests.access_helpers import call
from oauth.models import OAuthApplication
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_member(organization: Organization, oauth_org_member: OrganizationMember) -> OrganizationMember:
    """A person who is both a member and staff."""
    OrganizationStaff.objects.create(organization=organization, user=oauth_org_member.user)
    return oauth_org_member


@pytest.fixture(params=["member_page", "blacklist"])
def ban(request: pytest.FixtureRequest, oauth_app: OAuthApplication) -> t.Callable[..., t.Any]:
    """Ban ``member`` with an app token of ``actor`` that has ``scopes``, on each of the two routes."""

    def do_ban(actor: RevelUser, member: OrganizationMember, scopes: str) -> t.Any:
        client = Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(actor, oauth_app, scopes)}")
        slug, user_id = member.organization.slug, member.user_id
        if request.param == "member_page":
            return call(client, "PUT", "update_organization_member", {"status": "banned"}, slug=slug, user_id=user_id)
        return call(client, "POST", "create_blacklist_entry", {"user_id": str(user_id)}, slug=slug)

    return do_ban


def _is_staff(member: OrganizationMember) -> bool:
    return OrganizationStaff.objects.filter(organization=member.organization, user=member.user).exists()


def test_the_owner_bans_a_staff_member(
    organization: Organization, staff_member: OrganizationMember, ban: t.Callable[..., t.Any]
) -> None:
    response = ban(organization.owner, staff_member, "org:read org:members")

    assert response.status_code in (200, 201), response.content
    assert not _is_staff(staff_member)


def test_another_staff_member_cannot_ban_a_staff_member(
    organization: Organization,
    revel_user_factory: RevelUserFactory,
    staff_member: OrganizationMember,
    ban: t.Callable[..., t.Any],
) -> None:
    manager = OrganizationStaff.objects.create(organization=organization, user=revel_user_factory(email_verified=True))
    manager.permissions["default"]["manage_members"] = True
    manager.save()

    response = ban(manager.user, staff_member, "org:read org:members")

    assert response.status_code == 403
    assert response.json()["detail"] == "Only the organization owner can blacklist a staff member."
    assert _is_staff(staff_member)


def test_a_token_without_the_members_scope_cannot_ban(
    organization: Organization, staff_member: OrganizationMember, ban: t.Callable[..., t.Any]
) -> None:
    response = ban(organization.owner, staff_member, "org:read org:events")

    assert response.status_code == 403
    assert "org:members" in response["WWW-Authenticate"]
    assert _is_staff(staff_member)
