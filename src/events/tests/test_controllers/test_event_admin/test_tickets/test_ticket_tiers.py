"""Tests for TicketTier CRUD endpoints and membership restrictions."""

import json
import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, Organization, OrganizationStaff, TicketTier

pytestmark = pytest.mark.django_db


# --- Tests for TicketTier CRUD endpoints ---


def test_list_ticket_tiers_by_owner(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that an event owner can list ticket tiers."""
    url = reverse("api:list_ticket_tiers", kwargs={"event_id": event.pk})
    response = organization_owner_client.get(url)

    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2  # there's a default
    tier_ids = {r["id"] for r in data["results"]}
    assert str(event_ticket_tier.pk) in tier_ids


def test_list_ticket_tiers_by_staff_with_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that staff with invite_to_event permission can list ticket tiers."""
    url = reverse("api:list_ticket_tiers", kwargs={"event_id": event.pk})
    response = organization_staff_client.get(url)

    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2  # there's default
    tier_ids = {r["id"] for r in data["results"]}
    assert str(event_ticket_tier.pk) in tier_ids


@pytest.mark.parametrize(
    "client_fixture,expected_status_code", [("member_client", 403), ("nonmember_client", 403), ("client", 401)]
)
def test_list_ticket_tiers_unauthorized(
    request: pytest.FixtureRequest, client_fixture: str, expected_status_code: int, public_event: Event
) -> None:
    """Test that unauthorized users cannot list ticket tiers."""
    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:list_ticket_tiers", kwargs={"event_id": public_event.pk})

    response = client.get(url)
    assert response.status_code == expected_status_code


def test_create_ticket_tier_by_owner(organization_owner_client: Client, event: Event) -> None:
    """Test that an event owner can create a ticket tier."""
    from decimal import Decimal

    from events.models import TicketTier

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "Early Bird",
        "description": "Early bird discount ticket",
        "price": "25.00",
        "currency": "USD",
        "visibility": "public",
        "payment_method": "offline",
        "purchasable_by": "public",
        "total_quantity": 50,
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Early Bird"
    assert data["description"] == "Early bird discount ticket"
    assert data["price"] == "25.00"
    assert data["currency"] == "USD"
    assert data["visibility"] == "public"
    assert data["payment_method"] == "offline"
    assert data["purchasable_by"] == "public"
    assert data["total_quantity"] == 50
    assert data["total_available"] == 50

    # Verify in database
    tier = TicketTier.objects.get(pk=data["id"])
    assert tier.name == "Early Bird"
    assert tier.event == event
    assert tier.price == Decimal("25.00")


def test_create_ticket_tier_by_staff_with_permission(organization_staff_client: Client, event: Event) -> None:
    """Test that staff with edit_event permission can create a ticket tier."""
    from events.models import TicketTier

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {"name": "Staff Created", "price": "15.00", "visibility": "members-only", "purchasable_by": "members"}

    response = organization_staff_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Staff Created"
    assert TicketTier.objects.filter(pk=data["id"]).exists()


def test_create_ticket_tier_by_staff_without_permission(
    organization_staff_client: Client, event: Event, staff_member: OrganizationStaff
) -> None:
    """Test that staff without edit_event permission cannot create a ticket tier."""
    # Remove the edit_event permission
    perms = staff_member.permissions
    perms["default"]["manage_tickets"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {"name": "Should Fail", "price": "10.00"}

    response = organization_staff_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 403


@pytest.mark.parametrize(
    "client_fixture,expected_status_code", [("member_client", 403), ("nonmember_client", 403), ("client", 401)]
)
def test_create_ticket_tier_unauthorized(
    request: pytest.FixtureRequest, client_fixture: str, expected_status_code: int, public_event: Event
) -> None:
    """Test that unauthorized users cannot create ticket tiers."""
    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:create_ticket_tier", kwargs={"event_id": public_event.pk})
    payload = {"name": "Unauthorized", "price": "10.00"}

    response = client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == expected_status_code


def test_update_ticket_tier_by_owner(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that an event owner can update a ticket tier."""
    from decimal import Decimal

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    payload = {
        "name": "Updated General",
        "description": "Updated description",
        "price": "99.99",
        "visibility": "members-only",
        "purchasable_by": "members",
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Updated General"
    assert data["description"] == "Updated description"
    assert data["price"] == "99.99"
    assert data["visibility"] == "members-only"
    assert data["purchasable_by"] == "members"

    # Verify in database
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.name == "Updated General"
    assert event_ticket_tier.price == Decimal("99.99")
    assert event_ticket_tier.visibility == "members-only"


def test_update_ticket_tier_by_staff_with_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that staff with edit_event permission can update a ticket tier."""
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    payload = {"name": "Staff Updated General"}

    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.name == "Staff Updated General"


def test_update_ticket_tier_by_staff_without_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier, staff_member: OrganizationStaff
) -> None:
    """Test that staff without edit_event permission cannot update a ticket tier."""
    # Remove the edit_event permission
    perms = staff_member.permissions
    perms["default"]["manage_tickets"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    payload = {"name": "Should Fail"}

    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 403


def test_update_nonexistent_ticket_tier(organization_owner_client: Client, event: Event) -> None:
    """Test updating a nonexistent ticket tier returns 404."""
    from uuid import uuid4

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": uuid4()})
    payload = {"name": "Does not exist"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 404


def test_update_ticket_tier_wrong_event(
    organization_owner_client: Client, event: Event, public_event: Event, vip_tier: TicketTier
) -> None:
    """Test updating a ticket tier from a different event returns 404."""
    # vip_tier belongs to public_event, trying to access it via event should fail
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": vip_tier.pk})
    payload = {"name": "Wrong Event"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "client_fixture,expected_status_code", [("member_client", 403), ("nonmember_client", 403), ("client", 401)]
)
def test_update_ticket_tier_unauthorized(
    request: pytest.FixtureRequest,
    client_fixture: str,
    expected_status_code: int,
    public_event: Event,
    vip_tier: TicketTier,
) -> None:
    """Test that unauthorized users cannot update ticket tiers."""
    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:update_ticket_tier", kwargs={"event_id": public_event.pk, "tier_id": vip_tier.pk})
    payload = {"name": "Unauthorized"}

    response = client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == expected_status_code, response.content


def test_delete_ticket_tier_by_owner(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that an event owner can delete a ticket tier."""
    from events.models import TicketTier

    url = reverse("api:delete_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    response = organization_owner_client.delete(url)

    assert response.status_code == 204
    assert not TicketTier.objects.filter(pk=event_ticket_tier.pk).exists()


def test_delete_ticket_tier_by_staff_with_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that staff with edit_event permission can delete a ticket tier."""
    from events.models import TicketTier

    url = reverse("api:delete_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    response = organization_staff_client.delete(url)

    assert response.status_code == 204
    assert not TicketTier.objects.filter(pk=event_ticket_tier.pk).exists()


def test_delete_ticket_tier_by_staff_without_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier, staff_member: OrganizationStaff
) -> None:
    """Test that staff without edit_event permission cannot delete a ticket tier."""
    from events.models import TicketTier

    # Remove the edit_event permission
    perms = staff_member.permissions
    perms["default"]["manage_tickets"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:delete_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    response = organization_staff_client.delete(url)

    assert response.status_code == 403
    assert TicketTier.objects.filter(pk=event_ticket_tier.pk).exists()


def test_delete_nonexistent_ticket_tier(organization_owner_client: Client, event: Event) -> None:
    """Test deleting a nonexistent ticket tier returns 404."""
    from uuid import uuid4

    url = reverse("api:delete_ticket_tier", kwargs={"event_id": event.pk, "tier_id": uuid4()})
    response = organization_owner_client.delete(url)

    assert response.status_code == 404


def test_delete_ticket_tier_wrong_event(organization_owner_client: Client, event: Event, vip_tier: TicketTier) -> None:
    """Test deleting a ticket tier from a different event returns 404."""
    from events.models import TicketTier

    # vip_tier belongs to public_event, not event
    url = reverse("api:delete_ticket_tier", kwargs={"event_id": event.pk, "tier_id": vip_tier.pk})
    response = organization_owner_client.delete(url)

    assert response.status_code == 404
    assert TicketTier.objects.filter(pk=vip_tier.pk).exists()


@pytest.mark.parametrize(
    "client_fixture,expected_status_code", [("member_client", 403), ("nonmember_client", 403), ("client", 401)]
)
def test_delete_ticket_tier_unauthorized(
    request: pytest.FixtureRequest,
    client_fixture: str,
    expected_status_code: int,
    public_event: Event,
    vip_tier: TicketTier,
) -> None:
    """Test that unauthorized users cannot delete ticket tiers."""
    from events.models import TicketTier

    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:delete_ticket_tier", kwargs={"event_id": public_event.pk, "tier_id": vip_tier.pk})

    response = client.delete(url)
    assert response.status_code == expected_status_code
    assert TicketTier.objects.filter(pk=vip_tier.pk).exists()


def test_create_ticket_tier_with_sales_dates(organization_owner_client: Client, event: Event) -> None:
    """Test creating a ticket tier with sales start and end dates."""
    from datetime import timedelta

    start_date = event.start - timedelta(days=30)
    end_date = start_date + timedelta(days=5)

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "Limited Time",
        "price": "30.00",
        "sales_start_at": start_date.isoformat(),
        "sales_end_at": end_date.isoformat(),
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["name"] == "Limited Time"
    assert data["sales_start_at"] is not None
    assert data["sales_end_at"] is not None


def test_ticket_tier_crud_maintains_event_relationship(
    organization_owner_client: Client, event: Event, public_event: Event
) -> None:
    """Test that ticket tier operations respect event boundaries."""
    from events.models import TicketTier

    # Create tier for event
    create_url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {"name": "Event Tier", "price": "20.00"}

    response = organization_owner_client.post(create_url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    tier_id = response.json()["id"]

    # Verify tier belongs to correct event
    tier = TicketTier.objects.get(pk=tier_id)
    assert tier.event == event

    # List tiers for the correct event
    list_url = reverse("api:list_ticket_tiers", kwargs={"event_id": event.pk})
    response = organization_owner_client.get(list_url)
    assert response.status_code == 200
    assert response.json()["count"] == 2

    # List tiers for different event should be empty
    other_list_url = reverse("api:list_ticket_tiers", kwargs={"event_id": public_event.pk})
    response = organization_owner_client.get(other_list_url)
    assert response.status_code == 200
    assert response.json()["count"] == 1


# --- Tests for Ticket Tier Membership Restrictions ---


def test_create_ticket_tier_with_membership_tier_restrictions(
    organization_owner_client: Client, event: Event, organization: Organization
) -> None:
    """Test creating a ticket tier with membership tier restrictions."""
    from events.models import MembershipTier, TicketTier

    # Create membership tiers
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")
    silver_tier = MembershipTier.objects.create(organization=organization, name="Silver")

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "VIP Ticket",
        "price": "100.00",
        "visibility": "public",
        "payment_method": "offline",
        "purchasable_by": "members",
        "restricted_to_membership_tiers_ids": [str(gold_tier.id), str(silver_tier.id)],
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "VIP Ticket"
    assert data["restricted_to_membership_tiers"] is not None
    assert len(data["restricted_to_membership_tiers"]) == 2

    # Verify in database
    tier = TicketTier.objects.get(pk=data["id"])
    assert tier.restricted_to_membership_tiers.count() == 2
    tier_ids = set(tier.restricted_to_membership_tiers.values_list("id", flat=True))
    assert gold_tier.id in tier_ids
    assert silver_tier.id in tier_ids


def test_create_ticket_tier_with_invalid_membership_tier_id(organization_owner_client: Client, event: Event) -> None:
    """Test creating ticket tier with non-existent membership tier ID fails."""
    from uuid import uuid4

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "Invalid Tier",
        "price": "50.00",
        "purchasable_by": "members",
        "restricted_to_membership_tiers_ids": [str(uuid4())],  # Non-existent ID
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 404


def test_create_ticket_tier_with_wrong_organization_membership_tier(
    organization_owner_client: Client, event: Event, organization_owner_user: RevelUser
) -> None:
    """Test creating ticket tier with membership tier from different organization fails."""
    from events.models import MembershipTier, Organization

    # Create another organization with a tier
    other_org = Organization.objects.create(name="Other Org", slug="other-org", owner=organization_owner_user)
    other_tier = MembershipTier.objects.create(organization=other_org, name="Other Tier")

    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "Cross-Org Tier",
        "price": "50.00",
        "purchasable_by": "members",
        "restricted_to_membership_tiers_ids": [str(other_tier.id)],
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 404


def test_update_ticket_tier_add_membership_restrictions(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier, organization: Organization
) -> None:
    """Test updating a ticket tier to add membership tier restrictions."""
    from events.models import MembershipTier

    # Create membership tier
    platinum_tier = MembershipTier.objects.create(organization=organization, name="Platinum")

    # Initially no restrictions
    assert event_ticket_tier.restricted_to_membership_tiers.count() == 0

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    payload = {
        "purchasable_by": "members",
        "restricted_to_membership_tiers_ids": [str(platinum_tier.id)],
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert len(data["restricted_to_membership_tiers"]) == 1

    # Verify in database
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.restricted_to_membership_tiers.count() == 1
    assert event_ticket_tier.restricted_to_membership_tiers.first() == platinum_tier


def test_update_ticket_tier_replace_membership_restrictions(
    organization_owner_client: Client, event: Event, organization: Organization
) -> None:
    """Test updating a ticket tier to replace existing membership tier restrictions."""
    from events.models import MembershipTier, TicketTier

    # Create membership tiers
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")
    silver_tier = MembershipTier.objects.create(organization=organization, name="Silver")
    bronze_tier = MembershipTier.objects.create(organization=organization, name="Bronze")

    # Create tier with initial restrictions (must have purchasable_by=MEMBERS for restrictions)
    tier = TicketTier.objects.create(
        event=event,
        name="Restricted",
        price=50.00,
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        purchasable_by=TicketTier.PurchasableBy.MEMBERS,
    )
    tier.restricted_to_membership_tiers.add(gold_tier, silver_tier)

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
    payload = {
        "restricted_to_membership_tiers_ids": [str(bronze_tier.id)],
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    data = response.json()
    assert len(data["restricted_to_membership_tiers"]) == 1
    assert data["restricted_to_membership_tiers"][0]["name"] == "Bronze"

    # Verify in database
    tier.refresh_from_db()
    assert tier.restricted_to_membership_tiers.count() == 1
    assert tier.restricted_to_membership_tiers.first() == bronze_tier


def test_update_ticket_tier_clear_membership_restrictions(
    organization_owner_client: Client, event: Event, organization: Organization
) -> None:
    """Test updating a ticket tier to clear all membership tier restrictions."""
    from events.models import MembershipTier, TicketTier

    # Create membership tier
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")

    # Create tier with restrictions (must have purchasable_by=MEMBERS for restrictions)
    tier = TicketTier.objects.create(
        event=event,
        name="Restricted",
        price=50.00,
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        purchasable_by=TicketTier.PurchasableBy.MEMBERS,
    )
    tier.restricted_to_membership_tiers.add(gold_tier)

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
    payload: dict[str, list[str]] = {
        "restricted_to_membership_tiers_ids": [],  # Empty list to clear
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    # The response should show empty list or None for restricted tiers
    assert data["restricted_to_membership_tiers"] is None or data["restricted_to_membership_tiers"] == []

    # Verify in database
    tier.refresh_from_db()
    assert tier.restricted_to_membership_tiers.count() == 0


def test_update_ticket_tier_preserve_membership_restrictions_when_not_provided(
    organization_owner_client: Client, event: Event, organization: Organization
) -> None:
    """Test that not providing restricted_to_membership_tiers_ids preserves existing restrictions."""
    from events.models import MembershipTier, TicketTier

    # Create membership tier
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")

    # Create tier with restrictions (must have purchasable_by=MEMBERS for restrictions)
    tier = TicketTier.objects.create(
        event=event,
        name="Restricted",
        price=50.00,
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        purchasable_by=TicketTier.PurchasableBy.MEMBERS,
    )
    tier.restricted_to_membership_tiers.add(gold_tier)

    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
    payload = {
        "name": "Updated Name",
        # Not providing restricted_to_membership_tiers_ids
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["name"] == "Updated Name"
    assert len(data["restricted_to_membership_tiers"]) == 1

    # Verify restrictions are preserved
    tier.refresh_from_db()
    assert tier.restricted_to_membership_tiers.count() == 1
    assert tier.restricted_to_membership_tiers.first() == gold_tier


# --- Tests for Ticket Tier Reorder Endpoint ---


def test_reorder_ticket_tiers_by_owner(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that an event owner can reorder ticket tiers successfully.

    The event has two tiers: a default "General Admission" tier created by a signal
    and the event_ticket_tier fixture. Reordering should update display_order to
    match the submitted list position.
    """
    # Arrange
    default_tier = TicketTier.objects.filter(event=event).exclude(pk=event_ticket_tier.pk).get()
    # Submit in reverse order: event_ticket_tier first, default tier second
    desired_order = [str(event_ticket_tier.pk), str(default_tier.pk)]
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": event.pk})

    # Act
    response = organization_owner_client.patch(
        url, data=json.dumps({"tier_ids": desired_order}), content_type="application/json"
    )

    # Assert
    assert response.status_code == 204
    ordered_tiers = list(TicketTier.objects.filter(event=event).order_by("display_order"))
    assert ordered_tiers[0].pk == event_ticket_tier.pk
    assert ordered_tiers[1].pk == default_tier.pk
    assert ordered_tiers[0].display_order == 0
    assert ordered_tiers[1].display_order == 1


def test_reorder_ticket_tiers_by_staff_with_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that staff with manage_tickets permission can reorder tiers."""
    # Arrange
    default_tier = TicketTier.objects.filter(event=event).exclude(pk=event_ticket_tier.pk).get()
    desired_order = [str(event_ticket_tier.pk), str(default_tier.pk)]
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": event.pk})

    # Act
    response = organization_staff_client.patch(
        url, data=json.dumps({"tier_ids": desired_order}), content_type="application/json"
    )

    # Assert
    assert response.status_code == 204
    ordered_tiers = list(TicketTier.objects.filter(event=event).order_by("display_order"))
    assert ordered_tiers[0].pk == event_ticket_tier.pk
    assert ordered_tiers[1].pk == default_tier.pk


def test_reorder_ticket_tiers_by_staff_without_permission(
    organization_staff_client: Client, event: Event, event_ticket_tier: TicketTier, staff_member: OrganizationStaff
) -> None:
    """Test that staff without manage_tickets permission cannot reorder tiers."""
    # Arrange - remove manage_tickets permission
    perms = staff_member.permissions
    perms["default"]["manage_tickets"] = False
    staff_member.permissions = perms
    staff_member.save()

    default_tier = TicketTier.objects.filter(event=event).exclude(pk=event_ticket_tier.pk).get()
    desired_order = [str(event_ticket_tier.pk), str(default_tier.pk)]
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": event.pk})

    # Act
    response = organization_staff_client.patch(
        url, data=json.dumps({"tier_ids": desired_order}), content_type="application/json"
    )

    # Assert
    assert response.status_code == 403


def test_reorder_ticket_tiers_missing_tier_ids(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """Test that submitting a subset of the event's tier IDs returns 400.

    The service validates that tier_ids must match ALL tiers for the event exactly.
    Providing only one of the two tiers should be rejected.
    """
    # Arrange - only send one of the two tier IDs
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": event.pk})

    # Act
    response = organization_owner_client.patch(
        url, data=json.dumps({"tier_ids": [str(event_ticket_tier.pk)]}), content_type="application/json"
    )

    # Assert
    assert response.status_code == 400


def test_reorder_ticket_tiers_extra_foreign_tier_ids(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier, vip_tier: TicketTier
) -> None:
    """Test that including a tier ID from another event returns 400.

    The vip_tier belongs to public_event, not event. Including it along with
    the correct tiers should be rejected since the set won't match exactly.
    """
    # Arrange
    default_tier = TicketTier.objects.filter(event=event).exclude(pk=event_ticket_tier.pk).get()
    # Include both correct tiers plus the foreign vip_tier
    desired_order = [str(event_ticket_tier.pk), str(default_tier.pk), str(vip_tier.pk)]
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": event.pk})

    # Act
    response = organization_owner_client.patch(
        url, data=json.dumps({"tier_ids": desired_order}), content_type="application/json"
    )

    # Assert
    assert response.status_code == 400


@pytest.mark.parametrize(
    "client_fixture,expected_status_code", [("member_client", 403), ("nonmember_client", 403), ("client", 401)]
)
def test_reorder_ticket_tiers_unauthorized(
    request: pytest.FixtureRequest,
    client_fixture: str,
    expected_status_code: int,
    public_event: Event,
    vip_tier: TicketTier,
) -> None:
    """Test that unauthorized users cannot reorder ticket tiers."""
    # Arrange
    client: Client = request.getfixturevalue(client_fixture)
    default_tier = TicketTier.objects.filter(event=public_event).exclude(pk=vip_tier.pk).get()
    desired_order = [str(vip_tier.pk), str(default_tier.pk)]
    url = reverse("api:reorder_ticket_tiers", kwargs={"event_id": public_event.pk})

    # Act
    response = client.patch(url, data=json.dumps({"tier_ids": desired_order}), content_type="application/json")

    # Assert
    assert response.status_code == expected_status_code


# --- Regression: refund_policy through the controller (issue #381) ---
# RefundPolicy is a nested Pydantic model whose Decimal fields must reach the
# JSONField as JSON-serializable primitives. Exercise the HTTP path so the
# controller's model_dump() conversion is covered, not just the service layer.


def test_create_ticket_tier_with_refund_policy(organization_owner_client: Client, event: Event) -> None:
    """POST /ticket-tier accepts a nested refund_policy and persists it as JSON-serializable primitives."""
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "GA",
        "payment_method": "offline",
        "price": "20",
        "currency": "EUR",
        "allow_user_cancellation": True,
        "refund_policy": {
            "tiers": [{"hours_before_event": 24, "refund_percentage": 100}],
            "flat_fee": "0",
        },
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["allow_user_cancellation"] is True
    tier = TicketTier.objects.get(pk=data["id"])
    assert tier.refund_policy is not None
    assert tier.refund_policy["flat_fee"] == "0"
    assert tier.refund_policy["tiers"][0]["hours_before_event"] == 24
    assert tier.refund_policy["tiers"][0]["refund_percentage"] == "100"


def test_update_ticket_tier_with_refund_policy(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    """PUT /ticket-tier/{id} accepts a nested refund_policy without 'Value must be valid JSON' (issue #381)."""
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    payload = {
        "allow_user_cancellation": True,
        "cancellation_deadline_hours": 24,
        "refund_policy": {
            "tiers": [
                {"hours_before_event": 48, "refund_percentage": 100},
                {"hours_before_event": 24, "refund_percentage": 50},
            ],
            "flat_fee": "1.50",
        },
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.allow_user_cancellation is True
    assert event_ticket_tier.cancellation_deadline_hours == 24
    assert event_ticket_tier.refund_policy is not None
    assert event_ticket_tier.refund_policy["flat_fee"] == "1.50"
    assert len(event_ticket_tier.refund_policy["tiers"]) == 2
    assert event_ticket_tier.refund_policy["tiers"][0]["refund_percentage"] == "100"
    assert event_ticket_tier.refund_policy["tiers"][1]["refund_percentage"] == "50"


# --- #1768: minute precision for brackets and the cancellation deadline ---


def _listed_tier(client: Client, event: Event, tier_id: str) -> dict[str, t.Any]:
    response = client.get(reverse("api:list_ticket_tiers", kwargs={"event_id": event.pk}))
    assert response.status_code == 200, response.content
    return next(row for row in response.json()["results"] if row["id"] == tier_id)


def test_create_ticket_tier_with_minutes_round_trips(organization_owner_client: Client, event: Event) -> None:
    """Minutes in brackets and the deadline are stored with both units, and the read returns both."""
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "GA",
        "payment_method": "offline",
        "price": "20",
        "currency": "EUR",
        "allow_user_cancellation": True,
        "cancellation_deadline_minutes": 90,
        "refund_policy": {
            "tiers": [
                {"minutes_before_event": 1110, "refund_percentage": 100},
                {"minutes_before_event": 100, "refund_percentage": 50},
            ],
            "flat_fee": "0",
        },
    }

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["cancellation_deadline_minutes"], body["cancellation_deadline_hours"]) == (90, 1)
    assert body["refund_policy"]["tiers"][0]["minutes_before_event"] == 1110
    assert body["refund_policy"]["tiers"][0]["hours_before_event"] == 18
    tier = TicketTier.objects.get(pk=body["id"])
    assert tier.refund_policy is not None
    assert tier.refund_policy["tiers"][1] == {
        "minutes_before_event": 100,
        "hours_before_event": 1,
        "refund_percentage": "50",
    }
    listed = _listed_tier(organization_owner_client, event, body["id"])
    assert listed["cancellation_deadline_minutes"] == 90
    assert listed["refund_policy"]["tiers"][1]["minutes_before_event"] == 100


def test_update_ticket_tier_with_hours_only_overwrites_stored_minutes(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    TicketTier.objects.filter(pk=event_ticket_tier.pk).update(
        cancellation_deadline_minutes=90, cancellation_deadline_hours=1
    )
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})

    response = organization_owner_client.put(
        url, data=json.dumps({"cancellation_deadline_hours": 5}), content_type="application/json"
    )

    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["cancellation_deadline_minutes"], body["cancellation_deadline_hours"]) == (300, 5)


def test_legacy_hours_only_tier_reads_back_as_minutes(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    TicketTier.objects.filter(pk=event_ticket_tier.pk).update(
        cancellation_deadline_minutes=None, cancellation_deadline_hours=3
    )
    listed = _listed_tier(organization_owner_client, event, str(event_ticket_tier.pk))
    assert (listed["cancellation_deadline_minutes"], listed["cancellation_deadline_hours"]) == (180, 3)


def test_update_ticket_tier_negative_minutes_is_422(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier
) -> None:
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})
    response = organization_owner_client.put(
        url, data=json.dumps({"cancellation_deadline_minutes": -1}), content_type="application/json"
    )
    assert response.status_code == 422


def test_create_ticket_tier_negative_bracket_minutes_is_422(organization_owner_client: Client, event: Event) -> None:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {
        "name": "GA",
        "price": "20",
        "refund_policy": {"tiers": [{"minutes_before_event": -5, "refund_percentage": 100}]},
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 422
