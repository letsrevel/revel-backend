"""Tests for organization admin core endpoints (details, media, contact email, Stripe)."""

import json
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test.client import Client
from django.urls import reverse
from PIL import Image

from accounts.jwt import create_token
from accounts.models import RevelUser
from common.models import SiteSettings
from common.utils import assert_image_equal
from events import schema
from events.models import (
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationQuestionnaire,
    OrganizationStaff,
)
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db


def _make_org_questionnaire(
    org: Organization,
    questionnaire_type: str = OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP,
) -> OrganizationQuestionnaire:
    q = Questionnaire.objects.create(name="Q", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    return OrganizationQuestionnaire.objects.create(
        organization=org, questionnaire=q, questionnaire_type=questionnaire_type
    )


# --- Tests for PUT /organization-admin/{slug} ---


def test_update_organization_by_owner(organization_owner_client: Client, organization: Organization) -> None:
    """Test that an organization owner can successfully update their organization."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"description": "New description by owner", "visibility": "public"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["description"] == "New description by owner"
    assert data["visibility"] == "public"
    organization.refresh_from_db()
    assert organization.description == "New description by owner"


def test_update_membership_subscription_policy(organization_owner_client: Client, organization: Organization) -> None:
    """membership_grace_period_days and membership_refund_policy are writable via PUT (issue #695)."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {
        "visibility": "public",
        "membership_grace_period_days": 14,
        "membership_refund_policy": "Full refund within 7 days.",
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    # The PUT echoes the full admin representation, so the written fields come back (issue #697).
    data = response.json()
    assert data["membership_grace_period_days"] == 14
    assert data["membership_refund_policy"] == "Full refund within 7 days."
    organization.refresh_from_db()
    assert organization.membership_grace_period_days == 14
    assert organization.membership_refund_policy == "Full refund within 7 days."


def test_update_membership_payment_instructions(organization_owner_client: Client, organization: Organization) -> None:
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "membership_payment_instructions": "  Bank transfer to IBAN AT00.  "}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    assert response.json()["membership_payment_instructions"] == "Bank transfer to IBAN AT00."
    organization.refresh_from_db()
    assert organization.membership_payment_instructions == "Bank transfer to IBAN AT00."


def test_update_response_uses_admin_detail_schema(
    organization_owner_client: Client, organization: Organization
) -> None:
    """PUT echoes OrganizationAdminDetailSchema, not the leaner retrieve schema (issue #697)."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    # Fields exclusive to the admin detail schema (absent from OrganizationRetrieveSchema).
    assert "contact_email_verified" in data
    assert "revenue_report_cadence" in data
    assert "membership_grace_period_days" in data


def test_get_organization_admin_has_membership_plans_counts_own_active_plans_only(
    organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """``has_membership_plans`` is True only for an active plan of this organization (#1603)."""
    url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
    other_org = Organization.objects.create(name="Other Org", slug="other-org-1603", owner=organization_owner_user)
    other_tier = MembershipTier.objects.create(organization=other_org, name="Other tier")
    MembershipSubscriptionPlan.objects.create(
        tier=other_tier, name="Other", price=Decimal("10.00"), currency="EUR", period_unit="month"
    )
    tier = MembershipTier.objects.create(organization=organization, name="Tier 1603")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier, name="Archived", price=Decimal("10.00"), currency="EUR", period_unit="month", is_active=False
    )
    assert organization_owner_client.get(url).json()["has_membership_plans"] is False

    plan.is_active = True
    plan.save(update_fields=["is_active"])
    assert organization_owner_client.get(url).json()["has_membership_plans"] is True


def test_update_membership_grace_period_rejects_negative(
    organization_owner_client: Client, organization: Organization
) -> None:
    """A negative grace period is rejected at the schema boundary (issue #695)."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "membership_grace_period_days": -1}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 422
    organization.refresh_from_db()
    assert organization.membership_grace_period_days == 7


def test_update_revival_window_and_eligibility_policy(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Revival window (issue #778) and membership-eligibility defaults (issue #777) are writable via PUT."""
    oq = _make_org_questionnaire(organization)
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {
        "visibility": "public",
        "membership_subscription_revival_window_days": 45,
        "default_membership_questionnaire_id": str(oq.id),
        "default_requires_membership_approval": True,
    }

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    data = response.json()
    assert data["membership_subscription_revival_window_days"] == 45
    assert data["default_membership_questionnaire_id"] == str(oq.id)
    assert data["default_requires_membership_approval"] is True
    organization.refresh_from_db()
    assert organization.membership_subscription_revival_window_days == 45
    assert organization.default_membership_questionnaire_id == oq.id
    assert organization.default_requires_membership_approval is True


def test_update_requires_full_profile_persists_and_is_returned(
    organization_owner_client: Client, organization: Organization
) -> None:
    """The full-profile flag is writable via PUT and shows in the admin read schema (#1853)."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "requires_full_profile": True}

    response = organization_owner_client.put(url, data=orjson.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    assert response.json()["requires_full_profile"] is True
    organization.refresh_from_db()
    assert organization.requires_full_profile is True
    detail = organization_owner_client.get(reverse("api:get_organization_admin", kwargs={"slug": organization.slug}))
    assert detail.status_code == 200
    assert detail.json()["requires_full_profile"] is True


def test_update_revival_window_rejects_negative(organization_owner_client: Client, organization: Organization) -> None:
    """A negative revival window is rejected at the schema boundary (ge=0)."""
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "membership_subscription_revival_window_days": -1}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 422


def test_update_default_questionnaire_rejects_cross_org(
    organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """A default questionnaire belonging to another org is rejected with 400."""
    other_org = Organization.objects.create(name="Other Org", slug="other-org", owner=organization_owner_user)
    other_oq = _make_org_questionnaire(other_org)
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "default_membership_questionnaire_id": str(other_oq.id)}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    organization.refresh_from_db()
    assert organization.default_membership_questionnaire_id is None


def test_update_default_questionnaire_rejects_wrong_type(
    organization_owner_client: Client, organization: Organization
) -> None:
    """A non-MEMBERSHIP questionnaire is rejected with 400."""
    feedback_oq = _make_org_questionnaire(
        organization, questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.FEEDBACK
    )
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "default_membership_questionnaire_id": str(feedback_oq.id)}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    organization.refresh_from_db()
    assert organization.default_membership_questionnaire_id is None


def test_upload_organization_logo_by_owner(
    organization_owner_client: Client, organization: Organization, png_file: SimpleUploadedFile, png_bytes: bytes
) -> None:
    """Test that an organization owner can successfully upload their logo."""
    url = reverse("api:org_upload_logo", kwargs={"slug": organization.slug})

    response = organization_owner_client.post(url, data={"logo": png_file}, format="multipart")

    assert response.status_code == 200
    organization.refresh_from_db()
    organization.logo.seek(0)
    assert_image_equal(organization.logo.read(), png_bytes)


def test_upload_organization_cover_art_by_owner(
    organization_owner_client: Client, organization: Organization, png_file: SimpleUploadedFile, png_bytes: bytes
) -> None:
    """Test that an organization owner can successfully update their cover art."""
    url = reverse("api:org_upload_cover_art", kwargs={"slug": organization.slug})

    response = organization_owner_client.post(url, data={"cover_art": png_file}, format="multipart")

    assert response.status_code == 200
    organization.refresh_from_db()
    organization.cover_art.seek(0)
    assert_image_equal(organization.cover_art.read(), png_bytes)


def test_delete_organization_logo_by_owner(
    organization_owner_client: Client, organization: Organization, png_file: SimpleUploadedFile
) -> None:
    """Test that an organization owner can successfully delete their logo."""
    # First upload a logo
    upload_url = reverse("api:org_upload_logo", kwargs={"slug": organization.slug})
    organization_owner_client.post(upload_url, data={"logo": png_file}, format="multipart")
    organization.refresh_from_db()
    assert organization.logo

    # Now delete it
    delete_url = reverse("api:org_delete_logo", kwargs={"slug": organization.slug})
    response = organization_owner_client.delete(delete_url)

    assert response.status_code == 204
    organization.refresh_from_db()
    assert not organization.logo


def test_delete_organization_cover_art_by_owner(
    organization_owner_client: Client, organization: Organization, png_file: SimpleUploadedFile
) -> None:
    """Test that an organization owner can successfully delete their cover art."""
    # First upload cover art
    upload_url = reverse("api:org_upload_cover_art", kwargs={"slug": organization.slug})
    organization_owner_client.post(upload_url, data={"cover_art": png_file}, format="multipart")
    organization.refresh_from_db()
    assert organization.cover_art

    # Now delete it
    delete_url = reverse("api:org_delete_cover_art", kwargs={"slug": organization.slug})
    response = organization_owner_client.delete(delete_url)

    assert response.status_code == 204
    organization.refresh_from_db()
    assert not organization.cover_art


def test_delete_organization_logo_when_none_exists(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Test that deleting a logo when none exists is idempotent (returns 204)."""
    assert not organization.logo

    url = reverse("api:org_delete_logo", kwargs={"slug": organization.slug})
    response = organization_owner_client.delete(url)

    assert response.status_code == 204


def test_delete_organization_logo_by_staff_with_permission(
    organization_staff_client: Client,
    organization: Organization,
    staff_member: OrganizationStaff,
    png_file: SimpleUploadedFile,
) -> None:
    """Test that staff with edit_organization permission can delete logo."""
    # Grant permission
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    staff_member.permissions = perms
    staff_member.save()

    # Upload a logo first
    upload_url = reverse("api:org_upload_logo", kwargs={"slug": organization.slug})
    organization_staff_client.post(upload_url, data={"logo": png_file}, format="multipart")
    organization.refresh_from_db()
    assert organization.logo

    # Delete it
    delete_url = reverse("api:org_delete_logo", kwargs={"slug": organization.slug})
    response = organization_staff_client.delete(delete_url)

    assert response.status_code == 204
    organization.refresh_from_db()
    assert not organization.logo


def test_delete_organization_logo_by_staff_without_permission(
    organization_staff_client: Client,
    organization_owner_client: Client,
    organization: Organization,
    staff_member: OrganizationStaff,
    png_file: SimpleUploadedFile,
) -> None:
    """Test that staff without edit_organization permission cannot delete logo."""
    # Ensure permission is False
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = False
    staff_member.permissions = perms
    staff_member.save()

    # Upload a logo as owner first
    upload_url = reverse("api:org_upload_logo", kwargs={"slug": organization.slug})
    organization_owner_client.post(upload_url, data={"logo": png_file}, format="multipart")
    organization.refresh_from_db()
    assert organization.logo

    # Try to delete as staff without permission
    delete_url = reverse("api:org_delete_logo", kwargs={"slug": organization.slug})
    response = organization_staff_client.delete(delete_url)

    assert response.status_code == 403
    organization.refresh_from_db()
    assert organization.logo


@pytest.mark.parametrize(
    "client_fixture,expected_status_code",
    [("member_client", 403), ("nonmember_client", 403), ("client", 401)],
)
def test_delete_organization_logo_by_unauthorized_users(
    request: pytest.FixtureRequest, client_fixture: str, expected_status_code: int, organization: Organization
) -> None:
    """Test that users without owner/staff roles get appropriate error when trying to delete logo."""
    organization.visibility = "public"
    organization.save()
    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:org_delete_logo", kwargs={"slug": organization.slug})

    response = client.delete(url)
    assert response.status_code == expected_status_code


def test_upload_organization_logo_replaces_old_file(
    organization_owner_client: Client, organization: Organization, png_file: SimpleUploadedFile
) -> None:
    """Test that uploading a new logo deletes the old one."""
    url = reverse("api:org_upload_logo", kwargs={"slug": organization.slug})

    # Upload first logo
    response1 = organization_owner_client.post(url, data={"logo": png_file}, format="multipart")
    assert response1.status_code == 200
    organization.refresh_from_db()
    old_logo_name = organization.logo.name

    # Upload second logo
    # Create a different image (blue square)
    img = Image.new("RGB", (150, 150), color="blue")
    img_bytes = BytesIO()
    img.save(img_bytes, format="PNG")
    img_bytes.seek(0)
    new_png_file = SimpleUploadedFile("new_logo.png", img_bytes.read(), content_type="image/png")

    response2 = organization_owner_client.post(url, data={"logo": new_png_file}, format="multipart")
    assert response2.status_code == 200
    organization.refresh_from_db()
    new_logo_name = organization.logo.name

    # Verify that the logo name changed (different file)
    assert old_logo_name != new_logo_name

    # Verify the new file is saved correctly
    assert organization.logo
    organization.logo.seek(0)
    saved_image = Image.open(organization.logo)
    assert saved_image.size == (150, 150)


def test_update_organization_by_staff_with_permission(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """Test that a staff member with 'edit_organization' permission can update."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"description": "Updated by staff", "visibility": "members-only"}

    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    organization.refresh_from_db()
    assert organization.description == "Updated by staff"


def test_update_organization_by_staff_without_permission(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """Test that a staff member without 'edit_organization' permission gets a 403."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"description": "This update should fail", "visibility": "public"}
    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 403


def test_staff_with_edit_permission_cannot_change_revenue_cadence(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """revenue_report_cadence is owner-only: staff with edit_organization gets a 403 (issue #570)."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    staff_member.permissions = perms
    staff_member.save()
    organization.billing_email = "billing@example.com"
    organization.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "revenue_report_cadence": "monthly"}
    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 403
    organization.refresh_from_db()
    assert organization.revenue_report_cadence == Organization.RevenueReportCadence.NONE


def test_owner_can_change_revenue_cadence(organization_owner_client: Client, organization: Organization) -> None:
    """The owner can still change revenue_report_cadence (issue #570)."""
    organization.billing_email = "billing@example.com"
    organization.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "revenue_report_cadence": "monthly"}
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    organization.refresh_from_db()
    assert organization.revenue_report_cadence == Organization.RevenueReportCadence.MONTHLY


def test_staff_with_edit_permission_cannot_change_membership_policy(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """membership policy belongs to manage_subscriptions: edit_organization alone gets a 403 (issue #695)."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    perms["default"]["manage_subscriptions"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "membership_grace_period_days": 0}
    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 403
    organization.refresh_from_db()
    assert organization.membership_grace_period_days == 7


def test_staff_with_manage_subscriptions_can_change_membership_policy(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """Staff with manage_subscriptions can change membership policy via the org-edit endpoint (issue #695)."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    perms["default"]["manage_subscriptions"] = True
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "membership_grace_period_days": 3, "membership_refund_policy": "Case by case."}
    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    organization.refresh_from_db()
    assert organization.membership_grace_period_days == 3
    assert organization.membership_refund_policy == "Case by case."


def test_edit_staff_resubmitting_unchanged_membership_policy_is_allowed(
    organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
) -> None:
    """The guard only rejects actual changes: resubmitting current values does not 403 (issue #695)."""
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = True
    perms["default"]["manage_subscriptions"] = False
    staff_member.permissions = perms
    staff_member.save()

    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    # Send the fields at their current default values (grace=7, refund="") → no change → allowed.
    payload = {"visibility": "public", "membership_grace_period_days": 7, "membership_refund_policy": ""}
    response = organization_staff_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200


@pytest.mark.parametrize(
    "client_fixture,expected_status_code",
    [("member_client", 403), ("nonmember_client", 403), ("client", 401)],
)
def test_update_organization_by_unauthorized_users(
    request: pytest.FixtureRequest, client_fixture: str, expected_status_code: int, organization: Organization
) -> None:
    """Test that users without owner/staff roles get a 403 when trying to update."""
    organization.visibility = "public"
    organization.save()
    client: Client = request.getfixturevalue(client_fixture)
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"description": "This should fail", "visibility": "public"}

    response = client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == expected_status_code


# --- Tests for GET /organization-admin/{slug} ---


class TestGetOrganizationAdmin:
    """Tests for the GET organization admin endpoint."""

    def test_get_organization_by_owner(self, organization_owner_client: Client, organization: Organization) -> None:
        """Test that an organization owner can get comprehensive organization details."""
        # Set some platform fee and stripe fields to test they are returned
        organization.platform_fee_fixed = 2.50
        organization.stripe_account_id = "acct_test123"
        organization.stripe_charges_enabled = True
        organization.stripe_details_submitted = True
        organization.membership_grace_period_days = 30
        organization.membership_refund_policy = "No refunds."
        organization.save()

        url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()

        # Membership subscription policy fields (issue #695)
        assert data["membership_grace_period_days"] == 30
        assert data["membership_refund_policy"] == "No refunds."

        # Verify basic fields
        assert data["id"] == str(organization.id)
        assert data["name"] == organization.name
        assert data["slug"] == organization.slug
        assert data["visibility"] == organization.visibility

        # Verify platform fee fields
        assert data["platform_fee_percent"] is not None
        assert data["platform_fee_fixed"] == "2.50"

        # Verify Stripe fields
        assert data["stripe_account_id"] == "acct_test123"
        assert data["stripe_charges_enabled"] is True
        assert data["stripe_details_submitted"] is True
        assert data["is_stripe_connected"] is True

    def test_get_organization_by_staff_with_permission(
        self, organization_staff_client: Client, organization: Organization, staff_member: OrganizationStaff
    ) -> None:
        """Test that staff with view_organization permission can get organization details."""
        # Grant permission
        perms = staff_member.permissions
        perms["default"]["view_organization"] = True
        staff_member.permissions = perms
        staff_member.save()

        url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
        response = organization_staff_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["slug"] == organization.slug

    @pytest.mark.parametrize(
        "client_fixture,expected_status_code",
        [("member_client", 403), ("nonmember_client", 404), ("client", 401)],
    )
    def test_get_organization_by_unauthorized_users(
        self, request: pytest.FixtureRequest, client_fixture: str, expected_status_code: int, organization: Organization
    ) -> None:
        """Test that users without owner/staff roles get appropriate error when trying to get organization details."""
        client: Client = request.getfixturevalue(client_fixture)
        url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})

        response = client.get(url)
        assert response.status_code == expected_status_code

    @pytest.mark.parametrize(
        "org_country,org_vat_id,org_vat_validated,expected_rate,expected_reverse_charge",
        [
            # Same country as the platform: domestic VAT applies.
            ("AT", "ATU12345678", True, "20.00", False),
            # Other EU country with a validated VAT ID: reverse charge, no VAT.
            ("DE", "DE123456789", True, "0.00", True),
            # Other EU country WITHOUT a validated VAT ID: platform domestic VAT.
            ("DE", "DE123456789", False, "20.00", False),
            # Outside the EU: export of services, no VAT.
            ("US", "", False, "0.00", False),
        ],
    )
    def test_get_organization_platform_fee_vat_context(
        self,
        organization_owner_client: Client,
        organization: Organization,
        org_country: str,
        org_vat_id: str,
        org_vat_validated: bool,
        expected_rate: str,
        expected_reverse_charge: bool,
    ) -> None:
        """The admin detail exposes the computed platform-fee VAT context (issue #866)."""
        site = SiteSettings.get_solo()
        site.platform_vat_country = "AT"
        site.platform_vat_rate = Decimal("20.00")
        site.save()
        organization.vat_country_code = org_country
        organization.vat_id = org_vat_id
        organization.vat_id_validated = org_vat_validated
        organization.save()

        url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["platform_fee_vat_rate"] == expected_rate
        assert data["platform_fee_reverse_charge"] is expected_reverse_charge

    def test_get_organization_without_stripe_connection(
        self, organization_owner_client: Client, organization: Organization
    ) -> None:
        """Test that organization details are correctly returned when Stripe is not connected."""
        # Ensure Stripe is not connected
        organization.stripe_account_id = None
        organization.stripe_charges_enabled = False
        organization.stripe_details_submitted = False
        organization.save()

        url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["stripe_account_id"] is None
        assert data["stripe_charges_enabled"] is False
        assert data["stripe_details_submitted"] is False
        assert data["is_stripe_connected"] is False


# --- Tests for POST /organization-admin/{slug}/update-contact-email ---


@pytest.mark.django_db(transaction=True)
class TestUpdateContactEmail:
    """Tests for the update-contact-email endpoint."""

    def test_update_contact_email_success(
        self, organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test updating contact email successfully."""
        url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
        payload = {"email": "newemail@example.com"}

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 200
        # Public schema hides contact_email when contact_method=NONE.
        organization.refresh_from_db()
        assert organization.contact_email == "newemail@example.com"
        assert organization.contact_email_verified is False

    def test_update_contact_email_auto_verifies_with_owner_email(
        self, organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that contact email is auto-verified when it matches owner's verified email."""
        organization_owner_user.email_verified = True
        organization_owner_user.email = "owner@example.com"
        organization_owner_user.save()

        url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
        payload = {"email": "owner@example.com"}

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 200
        organization.refresh_from_db()
        assert organization.contact_email == "owner@example.com"
        assert organization.contact_email_verified is True

    def test_update_contact_email_same_email_fails(
        self, organization_owner_client: Client, organization: Organization
    ) -> None:
        """Test that updating to the same email fails."""
        organization.contact_email = "existing@example.com"
        organization.save()

        url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
        payload = {"email": "existing@example.com"}

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400
        assert "already the contact email" in response.json()["detail"]

    def test_update_contact_email_requires_permission(self, member_client: Client, organization: Organization) -> None:
        """Test that updating contact email requires edit_organization permission."""
        url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
        payload = {"email": "newemail@example.com"}

        response = member_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 403

    def test_update_contact_email_unauthenticated_fails(self, client: Client, organization: Organization) -> None:
        """Test that unauthenticated users cannot update contact email."""
        url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
        payload = {"email": "newemail@example.com"}

        response = client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 401


# --- Tests for POST /organization-admin/{slug}/verify-contact-email ---


@pytest.mark.django_db(transaction=True)
class TestVerifyContactEmail:
    """Tests for the verify-contact-email endpoint."""

    def test_verify_contact_email_success(
        self, organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test verifying contact email with valid token."""

        organization.contact_email = "test@example.com"
        organization.contact_email_verified = False
        organization.save()

        # Create a valid token
        from django.utils import timezone

        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="test@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

        url = reverse("api:verify_contact_email", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(url, data={"token": token}, content_type="application/json")

        assert response.status_code == 200, response.content
        # contact_email_verified is no longer on the public schema; verify via DB.
        organization.refresh_from_db()
        assert organization.contact_email_verified is True

    def test_verify_contact_email_invalid_token_fails(
        self, organization_owner_client: Client, organization: Organization
    ) -> None:
        """Test that invalid token returns 400."""
        url = reverse("api:verify_contact_email", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(url, data={"token": "invalid-token"}, content_type="application/json")

        assert response.status_code == 400, response.content

    def test_verify_contact_email_wrong_email_fails(
        self, organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that verification fails when email has changed."""

        organization.contact_email = "current@example.com"
        organization.contact_email_verified = False
        organization.save()

        # Create a token for a different email
        from django.utils import timezone

        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="old@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

        url = reverse("api:verify_contact_email", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(url, data={"token": token}, content_type="application/json")

        assert response.status_code == 400, response.content
        assert "different email address" in response.json()["detail"]
        organization.refresh_from_db()
        assert organization.contact_email_verified is False

    def test_verify_contact_email_dotless_i_does_not_match(
        self, organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """A token for an address with a dotless i must not verify an address with a plain i."""
        organization.contact_email = "info@example.com"
        organization.contact_email_verified = False
        organization.save()

        from django.utils import timezone

        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="ınfo@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
        url = reverse("api:verify_contact_email", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(url, data={"token": token}, content_type="application/json")

        assert response.status_code == 400, response.content
        organization.refresh_from_db()
        assert organization.contact_email_verified is False


# --- Tests for contact_method on PUT and POST update-contact-email ---


def test_update_organization_set_contact_method_form_with_verified_email(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Owner can set contact_method=FORM when contact_email is verified."""
    organization.contact_email = "info@example.com"
    organization.contact_email_verified = True
    organization.save()
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "contact_method": "form"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 200
    organization.refresh_from_db()
    assert organization.contact_method == Organization.ContactMethod.FORM


def test_update_organization_rejects_email_method_without_verified_email(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Setting contact_method=EMAIL without a verified email is rejected with 400."""
    organization.contact_email = "info@example.com"
    organization.contact_email_verified = False
    organization.save()
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    payload = {"visibility": "public", "contact_method": "email"}

    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400


@patch("events.tasks.send_organization_contact_email_verification.delay")
def test_update_contact_email_self_heals_contact_method(
    mock_send: MagicMock, organization_owner_client: Client, organization: Organization
) -> None:
    """Changing contact_email forces contact_method back to NONE."""
    organization.contact_email = "old@example.com"
    organization.contact_email_verified = True
    organization.contact_method = Organization.ContactMethod.FORM
    organization.save()

    url = reverse("api:update_contact_email", kwargs={"slug": organization.slug})
    response = organization_owner_client.post(url, data={"email": "new@example.com"}, content_type="application/json")

    assert response.status_code == 200
    organization.refresh_from_db()
    assert organization.contact_email == "new@example.com"
    assert organization.contact_email_verified is False
    assert organization.contact_method == Organization.ContactMethod.NONE


def test_admin_detail_schema_exposes_contact_method_and_verified_flag(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Admin schema returns raw contact_method and contact_email_verified."""
    organization.contact_email = "info@example.com"
    organization.contact_email_verified = True
    organization.contact_method = Organization.ContactMethod.FORM
    organization.save()

    url = reverse("api:get_organization_admin", kwargs={"slug": organization.slug})
    response = organization_owner_client.get(url)

    assert response.status_code == 200
    body = response.json()
    assert body["contact_method"] == "form"
    assert body["contact_email_verified"] is True
    assert body["contact_email"] == "info@example.com"
