"""Tests for GET /events/{event_id}/attendees endpoint."""

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Event,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    Ticket,
)
from events.schema import AttendeeSchema
from events.tasks import build_attendee_visibility_flags

pytestmark = pytest.mark.django_db


def test_get_event_attendees(
    nonmember_client: Client,
    member_client: Client,
    organization_owner_client: Client,
    nonmember_user: RevelUser,
    member_user: RevelUser,
    public_event: Event,
    revel_user_factory: RevelUserFactory,
) -> None:
    """Test that the attendee list endpoint correctly respects user visibility preferences."""
    url = reverse("api:event_attendee_list", kwargs={"event_id": public_event.id})

    # --- Arrange ---

    # 1. Create attendees with different privacy preferences
    attendee_always = nonmember_user
    attendee_always.general_preferences.show_me_on_attendee_list = "always"
    attendee_always.general_preferences.save()

    attendee_never = member_user
    attendee_never.general_preferences.show_me_on_attendee_list = "never"
    attendee_never.general_preferences.save()

    attendee_members = revel_user_factory()
    attendee_members.general_preferences.show_me_on_attendee_list = "to_members"
    attendee_members.general_preferences.save()

    # 2. Make them attendees of the public event
    tier = public_event.ticket_tiers.first()
    assert tier is not None
    Ticket.objects.create(guest_name="Test Guest", event=public_event, user=nonmember_user, tier=tier)
    Ticket.objects.create(guest_name="Test Guest", event=public_event, user=attendee_always, tier=tier)
    Ticket.objects.create(guest_name="Test Guest", event=public_event, user=attendee_never, tier=tier)
    Ticket.objects.create(guest_name="Test Guest", event=public_event, user=attendee_members, tier=tier)

    # 3. For 'to_members' visibility to work, the viewer and target must be members.
    # member_user is already a member via the member_client fixture.
    # Let's also make the attendee a member.
    OrganizationMember.objects.create(organization=public_event.organization, user=attendee_members)

    # 4. Manually run the task that builds the visibility flags.
    build_attendee_visibility_flags(str(public_event.id))

    # --- Act & Assert ---

    # Case 1: Viewer is a non-member
    response_nonmember = nonmember_client.get(url)
    assert response_nonmember.status_code == 200
    data_nonmember = response_nonmember.json()
    assert data_nonmember["count"] == 1
    # Only the user with 'always' preference is visible
    assert data_nonmember["results"][0]["first_name"] == attendee_always.first_name

    # Case 2: Viewer is a member
    response_member = member_client.get(url)
    assert response_member.status_code == 200
    data_member = response_member.json()
    assert data_member["count"] == 2
    visible_fnames = {user["first_name"] for user in data_member["results"]}
    # 'always' and 'to_members' should be visible
    assert visible_fnames == {attendee_always.first_name, attendee_members.first_name}

    # Case 3: Viewer is the organization owner
    response_owner = organization_owner_client.get(url)
    assert response_owner.status_code == 200
    data_owner = response_owner.json()
    # Owner can see everyone regardless of preferences
    assert data_owner["count"] == 3
    visible_fnames_owner = {user["first_name"] for user in data_owner["results"]}
    assert visible_fnames_owner == {
        attendee_always.first_name,
        attendee_never.first_name,
        attendee_members.first_name,
    }


@pytest.mark.parametrize("viewer_client_fixture", ["nonmember_client", "organization_owner_client"])
def test_attendee_names_do_not_expose_the_address(
    request: pytest.FixtureRequest,
    viewer_client_fixture: str,
    nonmember_user: RevelUser,
    public_event: Event,
    revel_user_factory: RevelUserFactory,
) -> None:
    """A nameless attendee shows as "Attendee"; named attendees show their name."""
    viewer_client: Client = request.getfixturevalue(viewer_client_fixture)
    nameless = revel_user_factory(
        username="nameless.login@example.com",
        email="nameless.mail@example.com",
        first_name="",
        last_name="",
        preferred_name="",
    )
    preferred = revel_user_factory(preferred_name="Sunny", first_name="", last_name="")
    full = revel_user_factory(first_name="Ada", last_name="Lovelace", preferred_name="")

    nonmember_user.preferred_name = "Viewer"
    nonmember_user.save(update_fields=["preferred_name"])
    tier = public_event.ticket_tiers.first()
    assert tier is not None
    # The non-member holds a ticket too, so that they are an attendee who views the other attendees.
    Ticket.objects.create(guest_name="Viewer", event=public_event, user=nonmember_user, tier=tier)
    for attendee in (nameless, preferred, full):
        attendee.general_preferences.show_me_on_attendee_list = "always"
        attendee.general_preferences.save()
        Ticket.objects.create(guest_name="Test Guest", event=public_event, user=attendee, tier=tier)
    build_attendee_visibility_flags(str(public_event.id))

    response = viewer_client.get(reverse("api:event_attendee_list", kwargs={"event_id": public_event.id}))

    assert response.status_code == 200
    results = response.json()["results"]
    names = [result["display_name"] for result in results]
    # The owner also sees the viewer, who keeps the default preference and is hidden from other attendees.
    viewer_row = ["Viewer"] if viewer_client_fixture == "organization_owner_client" else []
    assert sorted(names) == sorted(["Attendee", "Sunny", "Ada Lovelace", *viewer_row])
    assert b"nameless.login" not in response.content
    assert b"nameless.mail" not in response.content
    assert nameless.get_display_name() == "nameless.login@example.com"


def test_erased_attendee_shows_as_deleted_user(revel_user_factory: RevelUserFactory) -> None:
    """An erased account has no name and keeps its own text."""
    erased = revel_user_factory(first_name="", last_name="", preferred_name="")
    erased.erased_at = timezone.now()

    assert AttendeeSchema.resolve_display_name(erased) == "Deleted user"


@pytest.mark.parametrize("viewer_client_fixture", ["nonmember_client", "organization_owner_client"])
def test_attendee_roles(
    request: pytest.FixtureRequest,
    viewer_client_fixture: str,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    public_event: Event,
    revel_user_factory: RevelUserFactory,
) -> None:
    """Owner and staff carry their role; others, and staff of another organization, carry none."""
    viewer_client: Client = request.getfixturevalue(viewer_client_fixture)
    organization = public_event.organization
    staff = revel_user_factory(preferred_name="Staff")
    hidden_staff = revel_user_factory(preferred_name="Hidden")
    foreign_staff = revel_user_factory(preferred_name="Foreign")
    for user in (organization_owner_user, staff, hidden_staff):
        OrganizationStaff.objects.create(organization=organization, user=user)  # The owner has a staff row too.
    other = Organization.objects.create(name="Other", slug="other", owner=revel_user_factory())
    OrganizationStaff.objects.create(organization=other, user=foreign_staff)

    organization_owner_user.preferred_name = "Owner"
    organization_owner_user.save(update_fields=["preferred_name"])
    nonmember_user.preferred_name = "Viewer"
    nonmember_user.save(update_fields=["preferred_name"])
    tier = public_event.ticket_tiers.first()
    assert tier is not None
    for attendee in (organization_owner_user, staff, hidden_staff, foreign_staff, nonmember_user):
        attendee.general_preferences.show_me_on_attendee_list = "never" if attendee == hidden_staff else "always"
        attendee.general_preferences.save()
        Ticket.objects.create(guest_name="Guest", event=public_event, user=attendee, tier=tier)
    build_attendee_visibility_flags(str(public_event.id))

    response = viewer_client.get(reverse("api:event_attendee_list", kwargs={"event_id": public_event.id}))

    assert response.status_code == 200
    roles = {result["display_name"]: result["role"] for result in response.json()["results"]}
    expected = {"Owner": "owner", "Staff": "staff", "Foreign": None, "Viewer": None}
    # Only a privileged viewer sees a staff member who opted out of the list.
    if viewer_client_fixture == "organization_owner_client":
        expected["Hidden"] = "staff"
    assert roles == expected
