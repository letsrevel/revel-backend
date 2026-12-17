"""Organization admin detail: the financial identity follows the view_organization_details permission."""

import json

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Organization, OrganizationStaff

pytestmark = pytest.mark.django_db

_HIDDEN_BLANK = (
    "vat_id",
    "tax_registration_number",
    "billing_name",
    "billing_address",
    "billing_address_line1",
    "billing_address_line2",
    "billing_postal_code",
    "billing_city",
    "billing_subdivision",
    "billing_country_code",
    "billing_email",
)


def _fill_financial_identity(org: Organization) -> None:
    org.stripe_account_id = "acct_123"
    org.stripe_account_email = "pay@example.com"
    org.vat_id = "DE123456789"
    org.vat_country_code = "DE"
    org.tax_registration_number = "TRN-1"
    org.billing_name = "Billing Name"
    org.billing_address = "Street 1, 10115 Berlin"
    org.billing_address_line1 = "Street 1"
    org.billing_address_line2 = "Floor 2"
    org.billing_postal_code = "10115"
    org.billing_city = "Berlin"
    org.billing_subdivision = "BE"
    org.billing_country_code = "DE"
    org.billing_email = "billing@example.com"
    org.save()


def _set_details_permission(staff_member: OrganizationStaff, value: bool) -> None:
    perms = staff_member.permissions
    perms["default"]["view_organization_details"] = value
    staff_member.permissions = perms
    staff_member.save()


def test_get_organization_admin_hides_financial_identity_without_permission(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """Staff without view_organization_details get the financial fields blanked, other fields stay."""
    _fill_financial_identity(organization)
    _set_details_permission(staff_member, False)

    response = organization_staff_client.get(reverse("api:get_organization_admin", kwargs={"slug": organization.slug}))

    assert response.status_code == 200
    data = response.json()
    assert data["stripe_account_id"] is None
    assert data["stripe_account_email"] is None
    for field in _HIDDEN_BLANK:
        assert data[field] == "", field
    assert data["vat_country_code"] == "DE"
    assert "vat_rate" in data
    assert data["slug"] == organization.slug
    assert response["ETag"]


def test_get_organization_admin_shows_financial_identity_with_permission(
    organization_staff_client: Client,
    organization_owner_client: Client,
    organization: Organization,
    staff_member: OrganizationStaff,
) -> None:
    """Staff with the permission (default) and the owner see the real values."""
    _fill_financial_identity(organization)
    url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})

    for client in (organization_staff_client, organization_owner_client):
        data = client.get(url).json()
        assert data["stripe_account_id"] == "acct_123"
        assert data["stripe_account_email"] == "pay@example.com"
        assert data["vat_id"] == "DE123456789"
        assert data["billing_email"] == "billing@example.com"
        assert data["billing_city"] == "Berlin"


def test_put_organization_admin_without_permission_hides_and_keeps_stored_values(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """Echoing the hidden GET body back through PUT changes nothing stored and the reply stays hidden."""
    _fill_financial_identity(organization)
    _set_details_permission(staff_member, False)
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    body = organization_staff_client.get(url).json()
    body["description"] = "Edited by staff"

    response = organization_staff_client.put(url, data=json.dumps(body), content_type="application/json")

    assert response.status_code == 200, response.content
    data = response.json()
    assert data["description"] == "Edited by staff"
    assert data["stripe_account_id"] is None
    assert data["stripe_account_email"] is None
    for field in _HIDDEN_BLANK:
        assert data[field] == "", field
    organization.refresh_from_db()
    assert organization.description == "Edited by staff"
    assert organization.stripe_account_id == "acct_123"
    assert organization.stripe_account_email == "pay@example.com"
    assert organization.vat_id == "DE123456789"
    assert organization.billing_name == "Billing Name"
    assert organization.billing_address_line1 == "Street 1"
    assert organization.billing_city == "Berlin"
    assert organization.billing_email == "billing@example.com"
    assert organization.tax_registration_number == "TRN-1"
