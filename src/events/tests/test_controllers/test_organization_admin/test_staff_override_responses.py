"""Saving and returning stored per-event staff permissions.

Every response that carries them must encode them.

The stored map has string keys, but the schema parses them to ``UUID``. ``json.dumps``
cannot encode ``UUID`` keys, so each of these routes returned 500.
"""

import json
import typing as t
import uuid

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember, OrganizationStaff, PermissionMap

pytestmark = pytest.mark.django_db

EVENT_ID = str(uuid.uuid4())


def _overrides() -> dict[str, t.Any]:
    return {EVENT_ID: PermissionMap(manage_event=True).model_dump(mode="json")}


@pytest.fixture
def staff_with_override(staff_member: OrganizationStaff) -> OrganizationStaff:
    """A staff member who has one stored per-event permission map."""
    staff_member.permissions = {**staff_member.permissions, "event_overrides": _overrides()}
    staff_member.save()
    return staff_member


def test_list_staff_returns_event_overrides(
    organization_owner_client: Client, organization: Organization, staff_with_override: OrganizationStaff
) -> None:
    url = reverse("api:list_organization_staff", kwargs={"slug": organization.slug})

    response = organization_owner_client.get(url)

    assert response.status_code == 200
    assert response.json()["results"][0]["permissions"]["event_overrides"] == _overrides()


def test_add_staff_with_event_overrides(
    organization_owner_client: Client, organization: Organization, nonmember_user: RevelUser
) -> None:
    OrganizationMember.objects.create(organization=organization, user=nonmember_user)
    url = reverse("api:create_organization_staff", kwargs={"slug": organization.slug, "user_id": nonmember_user.id})

    response = organization_owner_client.post(
        url, data=json.dumps({"event_overrides": _overrides()}), content_type="application/json"
    )

    assert response.status_code == 201
    assert response.json()["permissions"]["event_overrides"] == _overrides()
    staff = OrganizationStaff.objects.get(organization=organization, user=nonmember_user)
    assert staff.permissions["event_overrides"] == _overrides()


def test_my_permissions_returns_event_overrides(
    organization_staff_client: Client, organization: Organization, staff_with_override: OrganizationStaff
) -> None:
    response = organization_staff_client.get(reverse("api:my_permissions"))

    assert response.status_code == 200
    payload = response.json()["organization_permissions"][str(organization.id)]
    assert payload["event_overrides"] == _overrides()


def test_update_staff_permissions_rejects_a_non_uuid_event_key(
    organization_owner_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    url = reverse("api:update_staff_permissions", kwargs={"slug": organization.slug, "user_id": staff_member.user.id})

    response = organization_owner_client.put(
        url, data=json.dumps({"event_overrides": {"not-a-uuid": {}}}), content_type="application/json"
    )

    assert response.status_code == 422


def test_update_staff_permissions_omitted_default_keeps_stored(
    organization_owner_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """A PUT without default keeps a removed right removed; an explicit default replaces it."""
    # manage_subscriptions is True in the schema defaults, so a reset would grant it again.
    stored_default = PermissionMap(manage_subscriptions=False).model_dump(mode="json")
    staff_member.permissions = {"default": stored_default, "event_overrides": {}}
    staff_member.save()
    url = reverse("api:update_staff_permissions", kwargs={"slug": organization.slug, "user_id": staff_member.user.id})

    response = organization_owner_client.put(
        url, data=json.dumps({"event_overrides": _overrides()}), content_type="application/json"
    )

    assert response.status_code == 200
    staff_member.refresh_from_db()
    assert staff_member.permissions == {"default": stored_default, "event_overrides": _overrides()}

    response = organization_owner_client.put(url, data=json.dumps({"default": {}}), content_type="application/json")

    assert response.status_code == 200
    staff_member.refresh_from_db()
    assert staff_member.permissions["default"] == PermissionMap().model_dump(mode="json")


# ---- A right that an override leaves out (#2137) ----

NAMED = {EVENT_ID: {"check_in_attendees": True, "manage_tickets": False}}


def test_a_saved_override_holds_and_returns_only_the_named_rights(
    organization_owner_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    kwargs = {"slug": organization.slug, "user_id": staff_member.user.id}

    response = organization_owner_client.put(
        reverse("api:update_staff_permissions", kwargs=kwargs),
        data=json.dumps({"event_overrides": NAMED}),
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["permissions"]["event_overrides"] == NAMED
    staff_member.refresh_from_db()
    assert staff_member.permissions["event_overrides"] == NAMED
    listed = organization_owner_client.get(reverse("api:list_organization_staff", kwargs={"slug": organization.slug}))
    assert listed.json()["results"][0]["permissions"]["event_overrides"] == NAMED


def test_a_new_staff_member_gets_only_the_named_rights(
    organization_owner_client: Client, organization: Organization, nonmember_user: RevelUser
) -> None:
    OrganizationMember.objects.create(organization=organization, user=nonmember_user)
    kwargs = {"slug": organization.slug, "user_id": nonmember_user.id}

    response = organization_owner_client.post(
        reverse("api:create_organization_staff", kwargs=kwargs),
        data=json.dumps({"event_overrides": NAMED}),
        content_type="application/json",
    )

    assert response.status_code == 201
    assert response.json()["permissions"]["event_overrides"] == NAMED
    staff = OrganizationStaff.objects.get(organization=organization, user=nonmember_user)
    assert staff.permissions["event_overrides"] == NAMED


@pytest.mark.parametrize("override", [NAMED[EVENT_ID], {}, {"check_in_attendees": True, "retired_right": True}])
def test_my_permissions_returns_only_the_named_rights(
    organization_staff_client: Client,
    organization: Organization,
    staff_member: OrganizationStaff,
    override: dict[str, bool],
) -> None:
    """A stored right that no longer exists is left out and does not break the response."""
    permissions = {**staff_member.permissions, "event_overrides": {EVENT_ID: override}}
    OrganizationStaff.objects.filter(pk=staff_member.pk).update(permissions=permissions)

    response = organization_staff_client.get(reverse("api:my_permissions"))

    assert response.status_code == 200
    payload = response.json()["organization_permissions"][str(organization.id)]
    assert payload["event_overrides"] == {EVENT_ID: {k: v for k, v in override.items() if k != "retired_right"}}


def test_an_override_rejects_null(
    organization_owner_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    url = reverse("api:update_staff_permissions", kwargs={"slug": organization.slug, "user_id": staff_member.user.id})

    response = organization_owner_client.put(
        url, data=json.dumps({"event_overrides": {EVENT_ID: {"edit_event": None}}}), content_type="application/json"
    )

    assert response.status_code == 422
