"""``Organization.has_org_permission`` honours the per-event override (#1917, #2137)."""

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


@pytest.mark.parametrize("default", [True, False])
@pytest.mark.parametrize(
    "override",
    [{"manage_tickets": True}, {"manage_tickets": False}, {"edit_event": True}, {"edit_event": False}, {}],
    ids=["named-true", "named-false", "left-out", "left-out-false", "empty"],
)
def test_an_override_changes_only_the_rights_it_names(
    organization: Organization,
    organization_staff_user: RevelUser,
    event: Event,
    other_event: Event,
    default: bool,
    override: dict[str, bool],
) -> None:
    _staff(organization, organization_staff_user, {"manage_tickets": default}, {event.id: override})
    user_id = organization_staff_user.id

    on_event = organization.has_org_permission(user_id, "manage_tickets", event_id=event.id)

    assert on_event is override.get("manage_tickets", default)
    assert organization.has_org_permission(user_id, "manage_tickets", event_id=other_event.id) is default
    assert organization.has_org_permission(user_id, "manage_tickets") is default


def test_a_right_that_no_map_names_is_denied(
    organization: Organization, organization_staff_user: RevelUser, event: Event
) -> None:
    _staff(organization, organization_staff_user, {}, {event.id: {"edit_event": True}})
    assert organization.has_org_permission(organization_staff_user.id, "manage_tickets", event_id=event.id) is False


def test_owner_is_always_allowed(organization: Organization, event: Event) -> None:
    assert organization.has_org_permission(organization.owner_id, "manage_tickets", event_id=event.id) is True
