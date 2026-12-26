"""Tests for organization admin token endpoints."""

import json
from datetime import timedelta

import pytest
from django.db.models import Q
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from common.tests.test_not_impersonated import GUARD_MESSAGE, impersonated_client, normal_client
from events.models import (
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    OrganizationToken,
    PermissionMap,
    PermissionsSchema,
)

pytestmark = pytest.mark.django_db


def test_list_organization_tokens(organization_owner_client: Client, organization: Organization) -> None:
    """Test that an organization owner can list tokens."""
    url = reverse("api:list_organization_tokens", kwargs={"slug": organization.slug})
    response = organization_owner_client.get(url)
    assert response.status_code == 200


def test_create_organization_token(organization_owner_client: Client, organization: Organization) -> None:
    """Test that an organization owner can create a token."""
    # Get the default tier
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")

    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "New Token",
        "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
        "membership_tier_id": str(default_tier.id),
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "New Token"


def test_create_organization_token_with_duration_zero_never_expires(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Creating an org token with ``duration=0`` yields ``expires_at=None`` and a valid token."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Never Expires Token",
        "duration": 0,
        "grants_membership": True,
        "membership_tier_id": str(default_tier.id),
        "max_uses": 1,
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["expires_at"] is None
    # Token must be returned by the validity filter
    assert OrganizationToken.objects.filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
        pk=data["id"],
    ).exists()


def test_create_organization_token_with_positive_duration_sets_future_expiry(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Sanity: positive duration still produces an ``expires_at`` in the future."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "60min Token",
        "duration": 60,
        "grants_membership": True,
        "membership_tier_id": str(default_tier.id),
        "max_uses": 1,
    }
    before = timezone.now()
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["expires_at"] is not None
    token = OrganizationToken.objects.get(pk=data["id"])
    assert token.expires_at is not None
    assert token.expires_at > before


def test_update_organization_token(
    organization_owner_client: Client, organization: Organization, organization_token: OrganizationToken
) -> None:
    """Test that an organization owner can update a token."""
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id})
    payload = {"name": "Updated Token Name"}
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Updated Token Name"


def test_delete_organization_token(
    organization_owner_client: Client, organization: Organization, organization_token: OrganizationToken
) -> None:
    """Test that an organization owner can delete a token."""
    url = reverse(
        "api:delete_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id}
    )
    response = organization_owner_client.delete(url)
    assert response.status_code == 204
    assert not OrganizationToken.objects.filter(id=organization_token.id).exists()


# --- Tests for privilege escalation on grants_staff_status ---


def _make_staff_client(organization: Organization, user: RevelUser) -> Client:
    """Helper: create a staff member with manage_members permission and return their client."""
    OrganizationStaff.objects.create(
        organization=organization,
        user=user,
        permissions=PermissionsSchema(default=PermissionMap(manage_members=True)).model_dump(mode="json"),
    )
    token = RefreshToken.for_user(user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(token.access_token)}")  # type: ignore[attr-defined]


def test_create_staff_granting_token_by_non_owner_returns_403(
    organization: Organization, organization_staff_user: RevelUser
) -> None:
    """Staff with manage_members permission cannot create staff-granting tokens."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    staff_client = _make_staff_client(organization, organization_staff_user)
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Staff Token",
        "grants_staff_status": True,
        "grants_membership": True,
        "membership_tier_id": str(default_tier.id),
    }
    response = staff_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 403


def test_create_staff_granting_token_by_owner_succeeds(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Organization owner can create tokens that grant staff status."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Staff Token",
        "grants_staff_status": True,
        "grants_membership": True,
        "membership_tier_id": str(default_tier.id),
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    assert response.json()["grants_staff_status"] is True


def test_update_token_to_grant_staff_status_by_non_owner_returns_403(
    organization: Organization, organization_staff_user: RevelUser, organization_token: OrganizationToken
) -> None:
    """Staff with manage_members permission cannot update a token to grant staff status."""
    staff_client = _make_staff_client(organization, organization_staff_user)
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id})
    payload = {"grants_staff_status": True}
    response = staff_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 403
    organization_token.refresh_from_db()
    assert not organization_token.grants_staff_status


def test_update_token_to_grant_staff_status_by_owner_succeeds(
    organization_owner_client: Client, organization: Organization, organization_token: OrganizationToken
) -> None:
    """Organization owner can update a token to grant staff status."""
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id})
    payload = {"grants_staff_status": True}
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    assert response.json()["grants_staff_status"] is True


def test_delete_staff_granting_token_by_owner_succeeds(
    organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser
) -> None:
    """Organization owner can delete a staff-granting token."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    staff_token = OrganizationToken.objects.create(
        organization=organization,
        name="Staff Token",
        issuer=organization_owner_user,
        grants_staff_status=True,
        grants_membership=True,
        membership_tier=default_tier,
    )
    url = reverse("api:delete_organization_token", kwargs={"slug": organization.slug, "token_id": staff_token.id})
    response = organization_owner_client.delete(url)
    assert response.status_code == 204
    assert not OrganizationToken.objects.filter(id=staff_token.id).exists()


def test_delete_staff_granting_token_by_non_owner_returns_403(
    organization: Organization, organization_staff_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Staff with manage_members permission cannot delete a staff-granting token."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    staff_token = OrganizationToken.objects.create(
        organization=organization,
        name="Staff Token",
        issuer=organization_owner_user,
        grants_staff_status=True,
        grants_membership=True,
        membership_tier=default_tier,
    )
    staff_client = _make_staff_client(organization, organization_staff_user)
    url = reverse("api:delete_organization_token", kwargs={"slug": organization.slug, "token_id": staff_token.id})
    response = staff_client.delete(url)
    assert response.status_code == 403
    assert OrganizationToken.objects.filter(id=staff_token.id).exists()


def test_delete_membership_only_token_by_non_owner_succeeds(
    organization: Organization, organization_staff_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Staff with manage_members permission can delete a membership-only token (no staff grant)."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    member_token = OrganizationToken.objects.create(
        organization=organization,
        name="Member Token",
        issuer=organization_owner_user,
        grants_staff_status=False,
        grants_membership=True,
        membership_tier=default_tier,
    )
    staff_client = _make_staff_client(organization, organization_staff_user)
    url = reverse("api:delete_organization_token", kwargs={"slug": organization.slug, "token_id": member_token.id})
    response = staff_client.delete(url)
    assert response.status_code == 204
    assert not OrganizationToken.objects.filter(id=member_token.id).exists()


# --- Tests for M-02: at least one grant must be enabled ---


def test_create_token_with_grants_membership_only_succeeds(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Token with only grants_membership=True can be created."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Member Token",
        "grants_membership": True,
        "grants_staff_status": False,
        "membership_tier_id": str(default_tier.id),
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["grants_membership"] is True
    assert data["grants_staff_status"] is False


def test_create_token_with_grants_staff_status_only_succeeds(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Token with only grants_staff_status=True can be created."""
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Staff Only Token",
        "grants_membership": False,
        "grants_staff_status": True,
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["grants_membership"] is False
    assert data["grants_staff_status"] is True


def test_create_token_with_both_grants_succeeds(organization_owner_client: Client, organization: Organization) -> None:
    """Token with both grants_membership=True and grants_staff_status=True can be created."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Full Access Token",
        "grants_membership": True,
        "grants_staff_status": True,
        "membership_tier_id": str(default_tier.id),
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["grants_membership"] is True
    assert data["grants_staff_status"] is True


def test_create_token_with_no_grants_returns_422(organization_owner_client: Client, organization: Organization) -> None:
    """Token with both grants_membership=False and grants_staff_status=False cannot be created."""
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {
        "name": "Useless Token",
        "grants_membership": False,
        "grants_staff_status": False,
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 422


def test_update_token_to_no_grants_both_explicit_returns_422(
    organization_owner_client: Client, organization: Organization, organization_token: OrganizationToken
) -> None:
    """Updating a token with both grants explicitly set to False is rejected."""
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id})
    payload = {
        "grants_membership": False,
        "grants_staff_status": False,
    }
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 422
    # Verify the token was not modified
    organization_token.refresh_from_db()
    assert organization_token.grants_membership is True


def test_update_token_disable_membership_when_staff_already_false_returns_422(
    organization_owner_client: Client, organization: Organization, organization_token: OrganizationToken
) -> None:
    """Disabling grants_membership on a token that already has grants_staff_status=False is rejected."""
    # The default organization_token has grants_membership=True, grants_staff_status=False
    assert organization_token.grants_membership is True
    assert organization_token.grants_staff_status is False

    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": organization_token.id})
    payload = {"grants_membership": False}
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 422
    # Verify the token was not modified
    organization_token.refresh_from_db()
    assert organization_token.grants_membership is True


def test_update_token_grant_membership_without_tier_returns_422(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
) -> None:
    """Enabling grants_membership on a token with no membership tier is rejected (422).

    Exercises ``OrganizationTokenMembershipTierRequiredError`` end-to-end now that the
    mapping lives in the events exception handlers (was a controller try/except → 422).
    """
    staff_token = OrganizationToken.objects.create(
        organization=organization,
        name="Staff Only",
        issuer=organization_owner_user,
        grants_staff_status=True,
        grants_membership=False,
    )
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": staff_token.id})
    payload = {"grants_membership": True}  # no membership_tier_id provided
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 422
    assert "detail" in response.json()
    staff_token.refresh_from_db()
    assert staff_token.grants_membership is False


def test_update_token_disable_staff_when_membership_true_succeeds(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
) -> None:
    """Disabling grants_staff_status on a token that has grants_membership=True succeeds."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    staff_token = OrganizationToken.objects.create(
        organization=organization,
        name="Staff Token",
        issuer=organization_owner_user,
        grants_staff_status=True,
        grants_membership=True,
        membership_tier=default_tier,
    )
    url = reverse("api:edit_organization_token", kwargs={"slug": organization.slug, "token_id": staff_token.id})
    payload = {"grants_staff_status": False}
    response = organization_owner_client.put(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    data = response.json()
    assert data["grants_staff_status"] is False
    assert data["grants_membership"] is True


def test_list_tokens_hides_staff_granting_tokens_from_non_owner(
    organization: Organization, organization_staff_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Non-owner managers do not see staff-granting tokens in the list; the owner does."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    staff_token = OrganizationToken.objects.create(
        organization=organization,
        name="Staff Token",
        issuer=organization_owner_user,
        grants_staff_status=True,
        grants_membership=True,
        membership_tier=default_tier,
    )
    member_token = OrganizationToken.objects.create(
        organization=organization,
        name="Member Token",
        issuer=organization_owner_user,
        grants_membership=True,
        membership_tier=default_tier,
    )
    url = reverse("api:list_organization_tokens", kwargs={"slug": organization.slug})

    staff_client = _make_staff_client(organization, organization_staff_user)
    ids = {r["id"] for r in staff_client.get(url).json()["results"]}
    assert member_token.id in ids
    assert staff_token.id not in ids

    owner_access = RefreshToken.for_user(organization_owner_user).access_token  # type: ignore[attr-defined]
    owner_client = Client(HTTP_AUTHORIZATION=f"Bearer {owner_access}")
    owner_ids = {r["id"] for r in owner_client.get(url).json()["results"]}
    assert {member_token.id, staff_token.id} <= owner_ids


def test_create_token_applies_documented_schema_defaults(
    organization_owner_client: Client, organization: Organization
) -> None:
    """Omitted ``max_uses`` and ``duration`` take the schema defaults (single use, 24h)."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    url = reverse("api:create_organization_token", kwargs={"slug": organization.slug})
    payload = {"name": "Defaults", "membership_tier_id": str(default_tier.id)}
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    token = OrganizationToken.objects.get(pk=response.json()["id"])
    assert token.max_uses == 1
    assert token.expires_at is not None
    assert timezone.now() + timedelta(hours=23) < token.expires_at < timezone.now() + timedelta(hours=25)


# --- Impersonated sessions may not mint, edit or delete invitation links ---


def test_token_writes_are_refused_in_an_impersonated_session(
    organization: Organization,
    organization_owner_user: RevelUser,
    superuser: RevelUser,
    organization_token: OrganizationToken,
) -> None:
    """Create, update and delete answer 403 for an impersonation token, and change nothing."""
    client = impersonated_client(organization_owner_user, superuser)
    slug = organization.slug
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    before = OrganizationToken.objects.count()

    created = client.post(
        reverse("api:create_organization_token", kwargs={"slug": slug}),
        data=json.dumps({"name": "Nope", "membership_tier_id": str(default_tier.id)}),
        content_type="application/json",
    )
    updated = client.put(
        reverse("api:edit_organization_token", kwargs={"slug": slug, "token_id": organization_token.id}),
        data=json.dumps({"name": "Renamed"}),
        content_type="application/json",
    )
    deleted = client.delete(
        reverse("api:delete_organization_token", kwargs={"slug": slug, "token_id": organization_token.id})
    )

    for response in (created, updated, deleted):
        assert response.status_code == 403, response.content
        assert response.json() == {"detail": GUARD_MESSAGE, "code": "impersonated_session"}
    assert OrganizationToken.objects.count() == before
    organization_token.refresh_from_db()
    assert organization_token.name != "Renamed"


def test_token_list_is_allowed_in_an_impersonated_session(
    organization: Organization, organization_owner_user: RevelUser, superuser: RevelUser
) -> None:
    client = impersonated_client(organization_owner_user, superuser)
    assert client.get(reverse("api:list_organization_tokens", kwargs={"slug": organization.slug})).status_code == 200


# --- Tokens: writes need manage_members in a normal session ---


@pytest.mark.parametrize("actor", ["plain_member", "staff_without_manage_members"])
def test_token_writes_are_refused_without_manage_members(
    organization: Organization,
    organization_token: OrganizationToken,
    member_user: RevelUser,
    organization_staff_user: RevelUser,
    actor: str,
) -> None:
    """A member or a staff member without manage_members cannot create, edit or delete tokens.

    The session is a normal one, so only the manage_members permission refuses these calls.
    """
    if actor == "plain_member":
        OrganizationMember.objects.create(organization=organization, user=member_user)
        client = normal_client(member_user)
    else:
        OrganizationStaff.objects.create(
            organization=organization,
            user=organization_staff_user,
            permissions=PermissionsSchema(default=PermissionMap(manage_members=False)).model_dump(mode="json"),
        )
        client = normal_client(organization_staff_user)

    slug = organization.slug
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    tokens_before = OrganizationToken.objects.count()
    name_before = organization_token.name

    created = client.post(
        reverse("api:create_organization_token", kwargs={"slug": slug}),
        data=json.dumps(
            {
                "name": "Unauthorised Token",
                "duration": 60,
                "grants_membership": True,
                "membership_tier_id": str(default_tier.id),
                "max_uses": 1,
            }
        ),
        content_type="application/json",
    )
    updated = client.put(
        reverse("api:edit_organization_token", kwargs={"slug": slug, "token_id": organization_token.id}),
        data=json.dumps({"name": "Renamed By Non Manager"}),
        content_type="application/json",
    )
    deleted = client.delete(
        reverse("api:delete_organization_token", kwargs={"slug": slug, "token_id": organization_token.id})
    )

    # Each refused call answers 403, not 404: both actors can see the organization.
    for response in (created, updated, deleted):
        assert response.status_code == 403, response.content
    assert OrganizationToken.objects.count() == tokens_before
    organization_token.refresh_from_db()
    assert organization_token.name == name_before
    assert OrganizationToken.objects.filter(pk=organization_token.pk).exists()


@pytest.mark.parametrize("field", ["grants_membership", "grants_staff_status"])
def test_list_organization_tokens_filters_by_grant(
    organization_owner_client: Client, organization: Organization, organization_owner_user: RevelUser, field: str
) -> None:
    """The list filters on each grant field (#1999)."""
    default_tier = MembershipTier.objects.get(organization=organization, name="General membership")
    member = OrganizationToken.objects.create(
        organization=organization,
        issuer=organization_owner_user,
        grants_membership=True,
        membership_tier=default_tier,
    )
    staff = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=True
    )
    url = reverse("api:list_organization_tokens", kwargs={"slug": organization.slug})

    response = organization_owner_client.get(url, {field: "true"})

    assert response.status_code == 200
    expected = member if field == "grants_membership" else staff
    assert [r["id"] for r in response.json()["results"]] == [expected.id]
