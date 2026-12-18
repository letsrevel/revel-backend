"""``Organization.has_org_permission`` honours the per-event override (#1917)."""

import uuid

import pytest

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationStaff

pytestmark = pytest.mark.django_db


@pytest.fixture
def other_event(organization: Organization, event: Event) -> Event:
    return Event.objects.create(
        organization=organization,
        name="Other",
        slug="other-1917",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        max_attendees=10,
        status="open",
        start=event.start,
    )


def _staff(
    organization: Organization,
    user: RevelUser,
    default: dict[str, bool],
    overrides: dict[uuid.UUID, dict[str, bool]],
) -> None:
    """Store raw maps: a ``PermissionMap`` would fill every missing key with its own default."""
    permissions = {"default": default, "event_overrides": {str(eid): m for eid, m in overrides.items()}}
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=permissions)


def test_uuid_event_id_hits_the_string_keyed_override(
    organization: Organization, organization_staff_user: RevelUser, event: Event
) -> None:
    _staff(organization, organization_staff_user, {"edit_event": False}, {event.id: {"edit_event": True}})
    assert organization.has_org_permission(organization_staff_user.id, "edit_event", event_id=event.id) is True
    assert organization.has_org_permission(organization_staff_user.id, "edit_event") is False


def test_non_empty_override_replaces_the_default(
    organization: Organization, organization_staff_user: RevelUser, event: Event, other_event: Event
) -> None:
    _staff(
        organization,
        organization_staff_user,
        {"manage_tickets": True},
        {event.id: {"edit_event": True}},
    )
    assert organization.has_org_permission(organization_staff_user.id, "manage_tickets", event_id=event.id) is False
    assert (
        organization.has_org_permission(organization_staff_user.id, "manage_tickets", event_id=other_event.id) is True
    )
    assert organization.has_org_permission(organization_staff_user.id, "manage_tickets") is True


def test_owner_is_always_allowed(organization: Organization, event: Event) -> None:
    assert organization.has_org_permission(organization.owner_id, "manage_tickets", event_id=event.id) is True
