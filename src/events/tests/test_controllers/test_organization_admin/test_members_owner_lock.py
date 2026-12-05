"""Owner-only staff routes read the stored owner under the organization row lock (#1668)."""

import typing as t
from unittest.mock import patch

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember, OrganizationStaff


@pytest.mark.django_db
class TestOwnerOnlyStaffRoutesUseTheStoredOwner:
    """An ownership transfer can commit after the route read the organization: the old owner is refused (#1668)."""

    @staticmethod
    def _transfer_after_read(new_owner: RevelUser) -> t.Any:
        from events.controllers.organization_admin.members import OrganizationAdminMembersController

        real_get_one = OrganizationAdminMembersController.get_one

        def stale_get_one(self: t.Any, slug: str) -> Organization:
            organization = real_get_one(self, slug)
            Organization.objects.filter(pk=organization.pk).update(owner=new_owner)
            return organization

        return patch.object(OrganizationAdminMembersController, "get_one", stale_get_one)

    def test_add_staff_refused(
        self,
        organization_owner_client: Client,
        organization: Organization,
        nonmember_user: RevelUser,
        django_user_model: type[RevelUser],
    ) -> None:
        new_owner = django_user_model.objects.create_user(username="new_owner", email="new_owner@example.com")
        OrganizationMember.objects.create(organization=organization, user=nonmember_user)
        url = reverse("api:create_organization_staff", kwargs={"slug": organization.slug, "user_id": nonmember_user.id})

        with self._transfer_after_read(new_owner):
            response = organization_owner_client.post(url, content_type="application/json")

        assert response.status_code == 403
        assert not OrganizationStaff.objects.filter(organization=organization, user=nonmember_user).exists()

    def test_update_staff_permissions_refused(
        self,
        organization_owner_client: Client,
        organization: Organization,
        staff_member: OrganizationStaff,
        django_user_model: type[RevelUser],
    ) -> None:
        new_owner = django_user_model.objects.create_user(username="new_owner", email="new_owner@example.com")
        url = reverse(
            "api:update_staff_permissions", kwargs={"slug": organization.slug, "user_id": staff_member.user.id}
        )
        payload = {"default": {"manage_members": True}, "event_overrides": {}}

        with self._transfer_after_read(new_owner):
            response = organization_owner_client.put(url, data=orjson.dumps(payload), content_type="application/json")

        assert response.status_code == 403
        staff_member.refresh_from_db()
        assert staff_member.permissions["default"].get("manage_members") is not True

    def test_remove_staff_refused(
        self,
        organization_owner_client: Client,
        organization: Organization,
        staff_member: OrganizationStaff,
        django_user_model: type[RevelUser],
    ) -> None:
        new_owner = django_user_model.objects.create_user(username="new_owner", email="new_owner@example.com")
        url = reverse(
            "api:remove_organization_staff", kwargs={"slug": organization.slug, "user_id": staff_member.user.id}
        )

        with self._transfer_after_read(new_owner):
            response = organization_owner_client.delete(url)

        assert response.status_code == 403
        assert OrganizationStaff.objects.filter(pk=staff_member.pk).exists()
