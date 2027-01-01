"""``ManagePotluckPermission`` follows the per-event staff override (#1917)."""

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationStaff, PermissionMap, PermissionsSchema, PotluckItem

pytestmark = pytest.mark.django_db


def _client(organization: Organization, user: RevelUser, event: Event, default: bool, override: bool | None) -> Client:
    """``override=None``: the event override names only another right."""
    schema = PermissionsSchema(
        default=PermissionMap(manage_potluck=default),
        event_overrides={
            event.id: {"view_organization_details": True} if override is None else {"manage_potluck": override}
        },
    )
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=schema.model_dump(mode="json"))
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def _delete(client: Client, event: Event) -> int:
    item = PotluckItem.objects.create(event=event, name="Cups", item_type="supplies")
    url = reverse("api:delete_potluck_item", kwargs={"event_id": event.id, "item_id": item.id})
    return int(client.delete(url).status_code)


def test_override_grants_when_default_off(
    organization: Organization, organization_staff_user: RevelUser, event: Event
) -> None:
    client = _client(organization, organization_staff_user, event, default=False, override=True)
    assert _delete(client, event) == 204


def test_override_revokes_when_default_on(
    organization: Organization, organization_staff_user: RevelUser, event: Event
) -> None:
    client = _client(organization, organization_staff_user, event, default=True, override=False)
    assert _delete(client, event) == 403
    assert PotluckItem.objects.filter(event=event).exists()


@pytest.mark.parametrize("default", [True, False])
def test_a_right_left_out_of_the_override_follows_the_default(
    organization: Organization, organization_staff_user: RevelUser, event: Event, default: bool
) -> None:
    client = _client(organization, organization_staff_user, event, default=default, override=None)
    assert (_delete(client, event) == 204) is default
