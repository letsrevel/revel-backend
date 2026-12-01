"""Tests for organization creation and contact-email verification in organization_service."""

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError

from accounts.jwt import blacklist as blacklist_token
from accounts.jwt import create_token
from accounts.models import RevelUser
from events import schema
from events.models import (
    Organization,
)
from events.service import organization_service


@pytest.mark.django_db(transaction=True)
class TestCreateOrganization:
    """Tests for the create_organization function."""

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_success(self, mock_send_email: MagicMock, nonmember_user: RevelUser) -> None:
        """Test that an organization is created successfully."""
        # Arrange
        nonmember_user.email_verified = True
        nonmember_user.save()

        # Act
        organization = organization_service.create_organization(
            owner=nonmember_user,
            name="Acme Collective",
            contact_email="contact@example.com",
            description="Test description",
        )

        # Assert
        assert organization.name == "Acme Collective"
        assert organization.owner == nonmember_user
        assert organization.description == "Test description"
        assert organization.contact_email == "contact@example.com"
        assert organization.contact_email_verified is False
        assert organization.visibility == Organization.Visibility.STAFF_ONLY

        # Check that verification email is sent
        assert mock_send_email.called
        call_args = mock_send_email.call_args[1]
        assert call_args["email"] == "contact@example.com"
        assert call_args["organization_name"] == "Acme Collective"
        assert "token" in call_args

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_with_owner_email_auto_verifies(
        self, mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Test that contact email is auto-verified when it matches owner's verified email."""
        # Arrange
        nonmember_user.email_verified = True
        nonmember_user.email = "owner@example.com"
        nonmember_user.save()

        # Act
        organization = organization_service.create_organization(
            owner=nonmember_user,
            name="Acme Collective",
            contact_email="owner@example.com",
            description="Test description",
        )

        # Assert
        assert organization.contact_email == "owner@example.com"
        assert organization.contact_email_verified is True

        # Check that no verification email is sent when auto-verified
        assert not mock_send_email.called

    def test_create_organization_user_already_owns_one_fails(self, organization: Organization) -> None:
        """Test that a user cannot create a second organization."""
        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(
                owner=organization.owner,
                name="Pebble Society",
                contact_email="contact@example.com",
            )
        assert exc_info.value.status_code == 400
        assert "already own an organization" in str(exc_info.value)

    def test_create_organization_with_unverified_owner_email(self, nonmember_user: RevelUser) -> None:
        """Test that contact email is not auto-verified when owner's email is unverified."""
        # Arrange
        nonmember_user.email_verified = False
        nonmember_user.email = "owner@example.com"
        nonmember_user.save()

        # Act
        organization = organization_service.create_organization(
            owner=nonmember_user,
            name="Acme Collective",
            contact_email="owner@example.com",
        )

        # Assert
        assert organization.contact_email == "owner@example.com"
        assert organization.contact_email_verified is False

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_rejects_hardcoded_reserved_token(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Test that the service rejects names containing a hardcoded reserved token."""
        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(
                owner=nonmember_user,
                name="Test Organization",
                contact_email="contact@example.com",
            )
        assert exc_info.value.status_code == 400
        assert "test" in str(exc_info.value).lower()

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_rejects_word_order_variant(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Test that the guard catches the reserved token regardless of position."""
        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(
                owner=nonmember_user,
                name="Choir Test",
                contact_email="contact@example.com",
            )
        assert exc_info.value.status_code == 400

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_rejects_db_token(self, _mock_send_email: MagicMock, nonmember_user: RevelUser) -> None:
        """Test that the guard reads from the DB-backed reserved-token list."""
        from events.models import ReservedSlugToken
        from events.utils.reserved_slug_tokens import invalidate_reserved_tokens_cache

        ReservedSlugToken.objects.create(token="forbidden", reason="")
        invalidate_reserved_tokens_cache()
        with pytest.raises(HttpError):
            organization_service.create_organization(
                owner=nonmember_user,
                name="My Forbidden Club",
                contact_email="contact@example.com",
            )

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_rejects_by_domain_name(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """A name that slugifies to ``by-domain`` would shadow GET /organizations/by-domain/{hostname}."""
        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(
                owner=nonmember_user,
                name="By Domain",
                contact_email="contact@example.com",
            )
        assert exc_info.value.status_code == 400
        assert not Organization.objects.filter(slug="by-domain").exists()

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_allows_name_containing_by_and_domain(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Only the exact slug is reserved; the words stay usable in longer names."""
        org = organization_service.create_organization(
            owner=nonmember_user,
            name="Domain Experts",
            contact_email="contact@example.com",
        )
        assert org.slug == "domain-experts"

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_allows_clean_name(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Test that a name with no reserved tokens passes the guard."""
        org = organization_service.create_organization(
            owner=nonmember_user,
            name="Acoustic Events Collective",
            contact_email="contact@example.com",
        )
        assert org.pk is not None

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_locks_owner_row(self, _mock_send_email: MagicMock, nonmember_user: RevelUser) -> None:
        """The owner's user row is locked FOR NO KEY UPDATE before the one-organization check (#1669)."""
        with CaptureQueriesContext(connection) as ctx:
            organization_service.create_organization(
                owner=nonmember_user, name="Locked Org", contact_email="contact@example.com"
            )

        assert any("accounts_reveluser" in q["sql"] and "FOR NO KEY UPDATE" in q["sql"] for q in ctx.captured_queries)

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_second_for_same_owner_rejected(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """A second organization for the same owner raises the existing 400."""
        organization_service.create_organization(owner=nonmember_user, name="First Org", contact_email="a@example.com")

        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(
                owner=nonmember_user, name="Second Org", contact_email="b@example.com"
            )

        assert exc_info.value.status_code == 400
        assert Organization.objects.filter(owner=nonmember_user).count() == 1

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_superuser_may_own_a_second_organization(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser
    ) -> None:
        """Superusers are exempt from the one-organization rule (#1669)."""
        nonmember_user.is_superuser = True
        nonmember_user.save(update_fields=["is_superuser"])
        organization_service.create_organization(owner=nonmember_user, name="First Org", contact_email="a@example.com")

        organization_service.create_organization(owner=nonmember_user, name="Second Org", contact_email="b@example.com")

        assert Organization.objects.filter(owner=nonmember_user).count() == 2

    @pytest.mark.parametrize("field", ["deletion_requested_at", "erased_at"])
    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_create_organization_refused_for_account_being_deleted(
        self, _mock_send_email: MagicMock, nonmember_user: RevelUser, field: str
    ) -> None:
        """An account with a pending deletion or an erased account cannot become an owner (#1669).

        The flag is set in the database only, so the stale in-memory user proves the check reads the locked row.
        """
        RevelUser.objects.filter(pk=nonmember_user.pk).update(**{field: timezone.now()})

        with pytest.raises(HttpError) as exc_info:
            organization_service.create_organization(owner=nonmember_user, name="Org", contact_email="a@example.com")

        assert exc_info.value.status_code == 403
        assert not Organization.objects.filter(owner=nonmember_user).exists()

    def test_concurrent_create_waits_for_the_lock_and_is_refused(self, nonmember_user: RevelUser) -> None:
        """A create that overlaps another create for the same owner waits on the user row, then gets 400 (#1669).

        Without the lock, the second create cannot see the first, uncommitted organization and both succeed.
        Needs ``transaction=True``: the two creates run on two connections.
        """
        errors: list[BaseException] = []

        def second_create() -> None:
            try:
                organization_service.create_organization(
                    owner=nonmember_user, name="Second Org", contact_email="b@example.com"
                )
            except BaseException as exc:  # handed to the main thread
                errors.append(exc)
            finally:
                connection.close()

        worker = threading.Thread(target=second_create)
        # One patch, opened and closed on this thread, spans the worker's whole life: a patch per thread would let
        # the two exits interleave and leave a mock on the module.
        with patch("events.tasks.send_organization_contact_email_verification.delay"):
            with transaction.atomic():
                organization_service.create_organization(
                    owner=nonmember_user, name="First Org", contact_email="a@example.com"
                )
                worker.start()
                worker.join(timeout=1.0)
                assert worker.is_alive(), "the second create must wait for the first create's user-row lock"
            worker.join(timeout=10.0)

        assert not worker.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], HttpError)
        assert errors[0].status_code == 400
        assert Organization.objects.filter(owner=nonmember_user).count() == 1


@pytest.mark.django_db(transaction=True)
class TestUpdateContactEmail:
    """Tests for the update_contact_email function."""

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_update_contact_email_success(
        self, mock_send_email: MagicMock, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test updating contact email successfully."""
        # Act
        token = organization_service.update_contact_email(
            organization=organization,
            new_email="newemail@example.com",
            requester=organization_owner_user,
        )

        # Assert
        organization.refresh_from_db()
        assert organization.contact_email == "newemail@example.com"
        assert organization.contact_email_verified is False
        assert token != ""
        assert mock_send_email.called
        mock_send_email.assert_called_once_with(
            email="newemail@example.com",
            token=token,
            organization_name=organization.name,
            organization_slug=organization.slug,
        )

    @patch("events.tasks.send_organization_contact_email_verification.delay")
    def test_update_contact_email_auto_verifies_with_user_email(
        self, mock_send_email: MagicMock, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that contact email is auto-verified when it matches requester's verified email."""
        # Arrange
        organization_owner_user.email_verified = True
        organization_owner_user.email = "owner@example.com"
        organization_owner_user.save()

        # Act
        token = organization_service.update_contact_email(
            organization=organization,
            new_email="owner@example.com",
            requester=organization_owner_user,
        )

        # Assert
        organization.refresh_from_db()
        assert organization.contact_email == "owner@example.com"
        assert organization.contact_email_verified is True
        assert token == ""  # No token needed when auto-verified

        # Check that no email is sent when auto-verified
        assert not mock_send_email.called

    def test_update_contact_email_same_email_fails(
        self, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that updating to the same email fails."""
        # Arrange
        organization.contact_email = "existing@example.com"
        organization.save()

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            organization_service.update_contact_email(
                organization=organization,
                new_email="existing@example.com",
                requester=organization_owner_user,
            )
        assert exc_info.value.status_code == 400
        assert "already the contact email" in str(exc_info.value)


@pytest.mark.django_db
class TestVerifyContactEmail:
    """Tests for the verify_contact_email function."""

    def test_verify_contact_email_success(self, organization: Organization, organization_owner_user: RevelUser) -> None:
        """Test verifying contact email with valid token."""
        # Arrange
        organization.contact_email = "test@example.com"
        organization.contact_email_verified = False
        organization.save()

        # Create a valid token
        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="test@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

        # Act
        verified_org = organization_service.verify_contact_email(token)

        # Assert
        assert verified_org.contact_email_verified is True
        assert verified_org.id == organization.id
        # The returned instance reflects the DB row, including the bumped updated_at.
        assert verified_org.updated_at > organization.updated_at

    def test_verify_contact_email_wrong_email_fails(
        self, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that verification fails when email has changed."""
        # Arrange
        organization.contact_email = "current@example.com"
        organization.contact_email_verified = False
        organization.save()

        # Create a token for a different email
        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="old@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            organization_service.verify_contact_email(token)
        assert exc_info.value.status_code == 400
        assert "different email address" in str(exc_info.value)

    def test_verify_contact_email_invalid_organization_fails(self, organization_owner_user: RevelUser) -> None:
        """Test that verification fails for non-existent organization."""
        # Arrange - Create a token for non-existent organization
        from uuid import uuid4

        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=uuid4(),  # Non-existent ID
            user_id=organization_owner_user.id,
            email="test@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            organization_service.verify_contact_email(token)
        assert exc_info.value.status_code == 400
        assert "Organization not found" in str(exc_info.value)

    def test_verify_contact_email_blacklisted_token_fails(
        self, organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        """Test that verification fails with blacklisted token."""
        # Arrange
        organization.contact_email = "test@example.com"
        organization.contact_email_verified = False
        organization.save()

        # Create and blacklist a token
        verification_payload = schema.VerifyOrganizationContactEmailJWTPayloadSchema(
            organization_id=organization.id,
            user_id=organization_owner_user.id,
            email="test@example.com",
            exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME,
        )
        token = create_token(verification_payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)
        blacklist_token(token)

        # Act & Assert
        with pytest.raises(HttpError):
            organization_service.verify_contact_email(token)
