# src/events/tests/test_controllers/test_blacklist_endpoints.py

"""Tests for blacklist and whitelist API endpoints.

Tests cover:
- Blacklist list, create and update (org admin)
- Whitelist request listing and whitelist entries (org admin)
- User-facing whitelist request creation
"""

import json

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Blacklist, Organization, WhitelistRequest

pytestmark = pytest.mark.django_db


# --- Fixtures ---


@pytest.fixture
def blacklist_target_user(django_user_model: type[RevelUser]) -> RevelUser:
    """User to be blacklisted in tests."""
    return django_user_model.objects.create_user(
        username="target",
        email="target@example.com",
        password="pass",
        first_name="Target",
        last_name="User",
    )


@pytest.fixture
def public_user_client(public_user: RevelUser) -> Client:
    """Client for a public user (non-admin)."""
    refresh = RefreshToken.for_user(public_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


# --- Blacklist List Endpoint Tests ---


class TestListBlacklistEntries:
    """Tests for GET /organizations/{slug}/blacklist/."""

    def test_lists_blacklist_entries(
        self,
        organization_owner_client: Client,
        organization: Organization,
        blacklist_target_user: RevelUser,
    ) -> None:
        """Owner should be able to list blacklist entries."""
        # Create some entries
        Blacklist.objects.create(
            organization=organization,
            email="bad1@example.com",
            created_by=organization.owner,
        )
        Blacklist.objects.create(
            organization=organization,
            user=blacklist_target_user,
            created_by=organization.owner,
        )

        url = reverse("api:list_blacklist_entries", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 2

    def test_filters_by_has_user(
        self,
        organization_owner_client: Client,
        organization: Organization,
        blacklist_target_user: RevelUser,
    ) -> None:
        """Should filter entries by whether they're linked to a user."""
        # Entry with user
        Blacklist.objects.create(
            organization=organization,
            user=blacklist_target_user,
            created_by=organization.owner,
        )
        # Entry without user
        Blacklist.objects.create(
            organization=organization,
            email="unlinked@example.com",
            created_by=organization.owner,
        )

        url = reverse("api:list_blacklist_entries", kwargs={"slug": organization.slug})

        # Filter has_user=true
        response = organization_owner_client.get(url, {"has_user": "true"})
        assert response.status_code == 200
        assert response.json()["count"] == 1

        # Filter has_user=false
        response = organization_owner_client.get(url, {"has_user": "false"})
        assert response.status_code == 200
        assert response.json()["count"] == 1


# --- Blacklist Create Endpoint Tests ---


class TestCreateBlacklistEntry:
    """Tests for POST /organizations/{slug}/blacklist/."""

    def test_creates_entry_manual_mode(self, organization_owner_client: Client, organization: Organization) -> None:
        """Should create entry with manual identifiers."""
        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})
        payload = {
            "email": "newbad@example.com",
            "reason": "Spamming",
            "first_name": "Bad",
            "last_name": "Actor",
        }

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 201
        data = response.json()
        assert data["email"] == "newbad@example.com"
        assert data["reason"] == "Spamming"
        assert Blacklist.objects.filter(email="newbad@example.com").exists()

    def test_returns_400_no_identifiers(self, organization_owner_client: Client, organization: Organization) -> None:
        """Should return 400 when no identifiers provided."""
        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})
        payload = {"reason": "No identifiers"}

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400

    def test_returns_400_duplicate_email(self, organization_owner_client: Client, organization: Organization) -> None:
        """Should return 400 when email already blacklisted."""
        # Create first entry
        Blacklist.objects.create(
            organization=organization,
            email="duplicate@example.com",
            created_by=organization.owner,
        )

        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})
        payload = {"email": "duplicate@example.com"}

        response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400


# --- Blacklist Update Endpoint Tests ---


class TestUpdateBlacklistEntry:
    """Tests for updating a single blacklist entry."""

    def test_update_blacklist_entry(self, organization_owner_client: Client, organization: Organization) -> None:
        """Should update reason and name fields."""
        entry = Blacklist.objects.create(
            organization=organization,
            email="update@example.com",
            reason="Old reason",
            first_name="Old",
            created_by=organization.owner,
        )

        url = reverse(
            "api:update_blacklist_entry",
            kwargs={"slug": organization.slug, "entry_id": entry.id},
        )
        payload = {"reason": "New reason", "first_name": "New"}

        response = organization_owner_client.patch(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 200
        entry.refresh_from_db()
        assert entry.reason == "New reason"
        assert entry.first_name == "New"


# --- Whitelist Request Listing Tests ---


class TestWhitelistRequestManagement:
    """Tests for whitelist request listing."""

    def test_list_whitelist_requests(
        self,
        organization_owner_client: Client,
        organization: Organization,
        public_user: RevelUser,
    ) -> None:
        """Should list whitelist requests for the organization."""
        WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            message="Please whitelist me",
        )

        url = reverse("api:list_whitelist_requests", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1

    def test_filter_whitelist_requests_by_status(
        self,
        organization_owner_client: Client,
        organization: Organization,
        public_user: RevelUser,
        django_user_model: type[RevelUser],
    ) -> None:
        """Should filter whitelist requests by status."""
        other_user = django_user_model.objects.create_user(username="other", email="other@test.com")

        WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            status=WhitelistRequest.Status.PENDING,
        )
        WhitelistRequest.objects.create(
            organization=organization,
            user=other_user,
            status=WhitelistRequest.Status.APPROVED,
        )

        url = reverse("api:list_whitelist_requests", kwargs={"slug": organization.slug})

        # Filter pending
        response = organization_owner_client.get(url, {"status": "pending"})
        assert response.json()["count"] == 1

        # Filter approved
        response = organization_owner_client.get(url, {"status": "approved"})
        assert response.json()["count"] == 1


# --- Whitelist Entry Management Tests ---


class TestWhitelistEntryManagement:
    """Tests for whitelist entry listing and deletion (APPROVED requests)."""

    def test_list_whitelist_excludes_pending_and_rejected(
        self,
        organization_owner_client: Client,
        organization: Organization,
        public_user: RevelUser,
        django_user_model: type[RevelUser],
    ) -> None:
        """Should only list APPROVED requests, not PENDING or REJECTED."""
        # Create APPROVED request
        WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            status=WhitelistRequest.Status.APPROVED,
            decided_by=organization.owner,
        )
        # Create PENDING request for another user
        pending_user = django_user_model.objects.create_user(
            username="pending_user", email="pending@example.com", password="pass"
        )
        WhitelistRequest.objects.create(
            organization=organization,
            user=pending_user,
            status=WhitelistRequest.Status.PENDING,
        )
        # Create REJECTED request for another user
        rejected_user = django_user_model.objects.create_user(
            username="rejected_user", email="rejected@example.com", password="pass"
        )
        WhitelistRequest.objects.create(
            organization=organization,
            user=rejected_user,
            status=WhitelistRequest.Status.REJECTED,
        )

        url = reverse("api:list_whitelist_entries", kwargs={"slug": organization.slug})
        response = organization_owner_client.get(url)

        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1  # Only APPROVED

    def test_delete_whitelist_entry(
        self,
        organization_owner_client: Client,
        organization: Organization,
        public_user: RevelUser,
    ) -> None:
        """Should delete a whitelist entry (APPROVED request)."""
        whitelist_request = WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            status=WhitelistRequest.Status.APPROVED,
            decided_by=organization.owner,
        )

        url = reverse(
            "api:delete_whitelist_entry",
            kwargs={"slug": organization.slug, "entry_id": whitelist_request.id},
        )
        response = organization_owner_client.delete(url)

        assert response.status_code == 204
        assert not WhitelistRequest.objects.filter(id=whitelist_request.id).exists()


# --- User-Facing Whitelist Request Tests ---


class TestCreateWhitelistRequestEndpoint:
    """Tests for POST /organizations/{slug}/whitelist-request/ (user-facing)."""

    def test_returns_400_no_fuzzy_matches(
        self,
        public_user_client: Client,
        organization: Organization,
        public_user: RevelUser,
    ) -> None:
        """Should return 400 when no fuzzy matches exist."""
        # User has different name from any blacklist entry
        public_user.first_name = "Unique"
        public_user.last_name = "Person"
        public_user.save()

        url = reverse("api:create_whitelist_request", kwargs={"slug": organization.slug})
        payload = {"message": "Test"}

        response = public_user_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400

    def test_returns_400_already_whitelisted(
        self,
        public_user_client: Client,
        organization: Organization,
        public_user: RevelUser,
    ) -> None:
        """Should return 400 when user is already whitelisted (has APPROVED request)."""
        public_user.first_name = "John"
        public_user.last_name = "Smith"
        public_user.save()

        # Create blacklist entry
        Blacklist.objects.create(
            organization=organization,
            first_name="John",
            last_name="Smith",
            created_by=organization.owner,
        )

        # Already whitelisted (has APPROVED request)
        WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            status=WhitelistRequest.Status.APPROVED,
            decided_by=organization.owner,
        )

        url = reverse("api:create_whitelist_request", kwargs={"slug": organization.slug})
        payload = {"message": "Test"}

        response = public_user_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400

    def test_returns_400_request_already_pending(
        self,
        public_user_client: Client,
        organization: Organization,
        public_user: RevelUser,
    ) -> None:
        """Should return 400 when pending request already exists."""
        public_user.first_name = "John"
        public_user.last_name = "Smith"
        public_user.save()

        Blacklist.objects.create(
            organization=organization,
            first_name="John",
            last_name="Smith",
            created_by=organization.owner,
        )

        # Already has pending request
        WhitelistRequest.objects.create(
            organization=organization,
            user=public_user,
            status=WhitelistRequest.Status.PENDING,
        )

        url = reverse("api:create_whitelist_request", kwargs={"slug": organization.slug})
        payload = {"message": "Test"}

        response = public_user_client.post(url, data=json.dumps(payload), content_type="application/json")

        assert response.status_code == 400


class TestCreateBlacklistEntryDuplicateIdentifiers:
    """A manual entry that repeats a telegram handle or phone number answers 400, not 500 (#1554)."""

    def test_duplicate_telegram_returns_400(
        self, organization_owner_client: Client, organization: Organization
    ) -> None:
        """'@Foo' normalizes to the stored 'foo'."""
        Blacklist.objects.create(organization=organization, telegram_username="foo", created_by=organization.owner)
        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(
            url, data=json.dumps({"telegram_username": "@Foo"}), content_type="application/json"
        )

        assert response.status_code == 400
        assert "Telegram username already exists" in response.json()["detail"]
        assert Blacklist.objects.filter(organization=organization).count() == 1

    def test_duplicate_phone_returns_400(self, organization_owner_client: Client, organization: Organization) -> None:
        """A repeated phone number is refused."""
        Blacklist.objects.create(organization=organization, phone_number="+393331234567", created_by=organization.owner)
        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(
            url, data=json.dumps({"phone_number": "+393331234567"}), content_type="application/json"
        )

        assert response.status_code == 400
        assert "phone number already exists" in response.json()["detail"]
        assert Blacklist.objects.filter(organization=organization).count() == 1


class TestCreateBlacklistEntryProvenance:
    """A linked existing entry keeps its real creator in the response (D2)."""

    def test_link_response_shows_original_creator(
        self,
        organization_owner_client: Client,
        organization: Organization,
        organization_staff_user: RevelUser,
        django_user_model: type[RevelUser],
    ) -> None:
        """The owner links an entry that a staff member created: created_by_name is the staff member."""
        RevelUser.objects.filter(pk=organization_staff_user.pk).update(first_name="Original", last_name="Creator")
        organization_staff_user.refresh_from_db()
        django_user_model.objects.create_user(username="holder", email="holder@example.com", email_verified=True)
        entry = Blacklist.objects.create(
            organization=organization, email="holder@example.com", created_by=organization_staff_user
        )
        url = reverse("api:create_blacklist_entry", kwargs={"slug": organization.slug})

        response = organization_owner_client.post(
            url, data=json.dumps({"email": "holder@example.com"}), content_type="application/json"
        )

        assert response.status_code == 201
        data = response.json()
        entry.refresh_from_db()
        assert data["id"] == str(entry.pk)
        assert data["user_id"] is not None
        assert data["created_by_name"] == organization_staff_user.get_display_name()
        assert entry.created_by == organization_staff_user
