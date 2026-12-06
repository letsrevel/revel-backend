"""Owner-only organization writes refuse impersonated sessions."""

import typing as t

import orjson
import pytest
from django.urls import reverse

from accounts.models import RevelUser
from common.tests.test_not_impersonated import GUARD_MESSAGE, impersonated_client
from events.models import Organization, OrganizationMember, OrganizationStaff

pytestmark = pytest.mark.django_db


def _refused(response: t.Any) -> None:
    assert response.status_code == 403, response.content
    assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}


def test_stripe_connect_refused_in_an_impersonated_session(
    organization: Organization, organization_owner_user: RevelUser, superuser: RevelUser
) -> None:
    url = reverse("api:stripe_connect", kwargs={"slug": organization.slug})
    response = impersonated_client(organization_owner_user, superuser).post(
        url, data=orjson.dumps({"email": "owner@example.com"}), content_type="application/json"
    )
    _refused(response)


def test_add_staff_refused_in_an_impersonated_session(
    organization: Organization,
    organization_owner_user: RevelUser,
    superuser: RevelUser,
    nonmember_user: RevelUser,
) -> None:
    OrganizationMember.objects.create(organization=organization, user=nonmember_user)
    url = reverse("api:create_organization_staff", kwargs={"slug": organization.slug, "user_id": nonmember_user.id})

    _refused(impersonated_client(organization_owner_user, superuser).post(url, content_type="application/json"))

    assert not OrganizationStaff.objects.filter(organization=organization, user=nonmember_user).exists()


def test_update_staff_permissions_refused_in_an_impersonated_session(
    organization: Organization,
    organization_owner_user: RevelUser,
    superuser: RevelUser,
    staff_member: OrganizationStaff,
) -> None:
    url = reverse("api:update_staff_permissions", kwargs={"slug": organization.slug, "user_id": staff_member.user.id})
    payload = {"default": {"manage_members": True}, "event_overrides": {}}

    response = impersonated_client(organization_owner_user, superuser).put(
        url, data=orjson.dumps(payload), content_type="application/json"
    )

    _refused(response)
    staff_member.refresh_from_db()
    assert staff_member.permissions["default"].get("manage_members") is not True
