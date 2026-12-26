"""The phone number in the members list and the single member needs ``manage_members``."""

import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember, OrganizationStaff, PermissionMap, PermissionsSchema

pytestmark = pytest.mark.django_db

PHONE = "+436601234567"


@pytest.fixture
def member_with_phone(organization: Organization, member_user: RevelUser) -> RevelUser:
    """A member of the organization who has a phone number and a picture."""
    member_user.phone_number = PHONE
    member_user.first_name = "Robin"
    member_user.profile_picture = "protected/profile-pictures/robin/pic.png"
    member_user.save(update_fields=["phone_number", "first_name", "profile_picture"])
    OrganizationMember.objects.create(organization=organization, user=member_user)
    return member_user


def _member_users(client: Client, organization: Organization, member: RevelUser) -> list[dict[str, t.Any]]:
    """The ``user`` object of ``member`` from the list route and from the single-member route."""
    listed = client.get(reverse("api:list_organization_members", kwargs={"slug": organization.slug}))
    single = client.get(
        reverse("api:get_organization_member", kwargs={"slug": organization.slug, "user_id": member.id})
    )
    assert listed.status_code == single.status_code == 200, (listed.content, single.content)
    [row] = listed.json()["results"]
    return [row["user"], single.json()["user"]]


def _allow_manage_members(staff_member: OrganizationStaff) -> None:
    staff_member.permissions = PermissionsSchema(default=PermissionMap(manage_members=True)).model_dump(mode="json")
    staff_member.save(update_fields=["permissions"])


def test_staff_without_permission_gets_null_phone(
    organization_staff_client: Client, organization: Organization, member_with_phone: RevelUser
) -> None:
    for user in _member_users(organization_staff_client, organization, member_with_phone):
        assert user["phone_number"] is None
        assert user["email"] == member_with_phone.email
        assert user["first_name"] == "Robin"
        assert user["profile_picture_url"]


def test_staff_with_permission_gets_phone(
    organization_staff_client: Client,
    organization: Organization,
    staff_member: OrganizationStaff,
    member_with_phone: RevelUser,
) -> None:
    _allow_manage_members(staff_member)
    for user in _member_users(organization_staff_client, organization, member_with_phone):
        assert user["phone_number"] == PHONE
        assert user["profile_picture_url"]


def test_owner_gets_phone(
    organization_owner_client: Client, organization: Organization, member_with_phone: RevelUser
) -> None:
    for user in _member_users(organization_owner_client, organization, member_with_phone):
        assert user["phone_number"] == PHONE


@pytest.mark.parametrize("payload", [{}, {"status": "paused"}])
def test_update_returns_phone(
    organization_owner_client: Client, organization: Organization, member_with_phone: RevelUser, payload: dict[str, str]
) -> None:
    response = organization_owner_client.put(
        reverse("api:update_organization_member", kwargs={"slug": organization.slug, "user_id": member_with_phone.id}),
        data=payload,
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["user"]["phone_number"] == PHONE


def test_staff_list_returns_phone(
    organization_owner_client: Client,
    organization: Organization,
    organization_staff_user: RevelUser,
    staff_member: OrganizationStaff,
) -> None:
    """The staff list needs ``manage_members`` itself, so its phone numbers are always there."""
    organization_staff_user.phone_number = PHONE
    organization_staff_user.save(update_fields=["phone_number"])
    response = organization_owner_client.get(reverse("api:list_organization_staff", kwargs={"slug": organization.slug}))
    assert response.status_code == 200, response.content
    assert [row["user"]["phone_number"] for row in response.json()["results"]] == [PHONE]


@pytest.mark.parametrize(("client_fixture", "status"), [("nonmember_client", 404), ("client", 401)])
def test_outsiders_are_refused(
    request: pytest.FixtureRequest,
    organization: Organization,
    member_with_phone: RevelUser,
    client_fixture: str,
    status: int,
) -> None:
    client: Client = request.getfixturevalue(client_fixture)
    for url in (
        reverse("api:list_organization_members", kwargs={"slug": organization.slug}),
        reverse("api:get_organization_member", kwargs={"slug": organization.slug, "user_id": member_with_phone.id}),
    ):
        assert client.get(url).status_code == status
