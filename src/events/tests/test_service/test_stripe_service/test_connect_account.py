"""Tests for Stripe Connect account management functions."""

import typing as t
from unittest.mock import Mock, patch

import pytest
import stripe

from common.service.stripe_connect_service import sync_account_status
from events.models import Event, Organization
from events.schema import StripeReturnTo
from events.service import stripe_service

pytestmark = pytest.mark.django_db


class TestCreateConnectAccount:
    """Test create_connect_account function."""

    @patch("stripe.Account.create")
    def test_creates_stripe_account_and_saves_id(
        self,
        mock_stripe_create: Mock,
        organization: Organization,
    ) -> None:
        """Test that a Stripe Connect account is created and ID is saved."""
        # Arrange
        mock_account = Mock()
        mock_account.id = "acct_test123"
        mock_stripe_create.return_value = mock_account

        # Act
        result = stripe_service.create_connect_account(organization, organization.owner.email)

        # Assert
        mock_stripe_create.assert_called_once_with(type="standard", email=organization.owner.email)
        organization.refresh_from_db()
        assert organization.stripe_account_id == "acct_test123"
        assert result == "acct_test123"

    @patch("stripe.Account.create")
    def test_handles_stripe_api_error(
        self,
        mock_stripe_create: Mock,
        organization: Organization,
    ) -> None:
        """Test that Stripe API errors are propagated."""
        # Arrange
        mock_stripe_create.side_effect = stripe.error.APIError("API Error")

        # Act & Assert
        with pytest.raises(stripe.error.APIError):
            stripe_service.create_connect_account(organization, organization.owner.email)

        # Verify organization wasn't modified
        organization.refresh_from_db()
        assert organization.stripe_account_id is None


class TestCreateAccountLink:
    """Test create_account_link function."""

    @pytest.mark.parametrize("return_to", [StripeReturnTo.SETTINGS, StripeReturnTo.WELCOME])
    @patch("stripe.AccountLink.create")
    def test_creates_onboarding_link(
        self,
        mock_stripe_create: Mock,
        return_to: StripeReturnTo,
        organization: Organization,
    ) -> None:
        """Both URLs point at the admin page named by ``return_to``."""
        from django.conf import settings

        # Arrange
        account_id = "acct_test123"
        mock_link = Mock()
        mock_link.url = "https://stripe.com/onboard/test"
        mock_stripe_create.return_value = mock_link

        # Act
        result = stripe_service.create_account_link(account_id, organization, return_to)

        # Assert — spelled out literally so a changed path is caught, not mirrored
        page = {StripeReturnTo.SETTINGS: "settings", StripeReturnTo.WELCOME: "welcome"}[return_to]
        admin_page = f"{settings.FRONTEND_BASE_URL}/org/{organization.slug}/admin/{page}"
        mock_stripe_create.assert_called_once_with(
            account=account_id,
            refresh_url=f"{admin_page}?stripe_refresh=true",
            return_url=f"{admin_page}?stripe_success=true",
            type="account_onboarding",
        )
        assert result == "https://stripe.com/onboard/test"

    @patch("stripe.AccountLink.create")
    def test_event_return_points_at_the_event_ticketing_tab(
        self, mock_stripe_create: Mock, organization: Organization, event: Event
    ) -> None:
        """``return_to=event`` sends the owner back to that event's editor, ticketing tab."""
        from django.conf import settings

        mock_stripe_create.return_value = Mock(url="https://stripe.com/onboard/test")

        stripe_service.create_account_link("acct_test123", organization, StripeReturnTo.EVENT, event)

        editor = f"{settings.FRONTEND_BASE_URL}/org/{organization.slug}/admin/events/{event.id}/edit?tab=ticketing"
        mock_stripe_create.assert_called_once_with(
            account="acct_test123",
            refresh_url=f"{editor}&stripe_refresh=true",
            return_url=f"{editor}&stripe_success=true",
            type="account_onboarding",
        )

    def test_event_return_without_event_is_an_error(self, organization: Organization) -> None:
        """The controller always resolves the event first; calling without one is a programming error."""
        with pytest.raises(ValueError):
            stripe_service.create_account_link("acct_test123", organization, StripeReturnTo.EVENT)

    @patch("stripe.AccountLink.create")
    def test_handles_stripe_api_error(self, mock_stripe_create: Mock, organization: Organization) -> None:
        """Test that Stripe API errors are propagated from create_account_link."""
        # Arrange
        mock_stripe_create.side_effect = stripe.error.APIError("API Error")
        account_id = "acct_test123"

        # Act & Assert
        with pytest.raises(stripe.error.APIError):
            stripe_service.create_account_link(account_id, organization, StripeReturnTo.SETTINGS)


class TestGetAccountDetails:
    """Test get_account_details function."""

    @patch("stripe.Account.retrieve")
    def test_retrieves_account_details(self, mock_stripe_retrieve: Mock) -> None:
        """Test that account details are retrieved from Stripe."""
        # Arrange
        account_id = "acct_test123"
        mock_account = Mock(spec=stripe.Account)
        mock_stripe_retrieve.return_value = mock_account

        # Act
        result = stripe_service.get_account_details(account_id)

        # Assert
        mock_stripe_retrieve.assert_called_once_with(account_id)
        assert result == mock_account

    @patch("stripe.Account.retrieve")
    def test_handles_stripe_api_error(self, mock_stripe_retrieve: Mock) -> None:
        """Test that Stripe API errors are propagated from get_account_details."""
        # Arrange
        mock_stripe_retrieve.side_effect = stripe.error.APIError("API Error")
        account_id = "acct_test123"

        # Act & Assert
        with pytest.raises(stripe.error.APIError):
            stripe_service.get_account_details(account_id)


class TestSyncAccountStatusInaccessibleAccount:
    """``sync_account_status`` must not blow up when the stored account is unreachable."""

    @pytest.fixture
    def connected_organization(self, organization: Organization) -> Organization:
        organization.stripe_account_id = "acct_gone"
        organization.stripe_charges_enabled = True
        organization.stripe_details_submitted = True
        organization.save(
            update_fields=["stripe_account_id", "stripe_charges_enabled", "stripe_details_submitted", "updated_at"]
        )
        return organization

    @pytest.mark.parametrize(
        "error",
        [
            stripe.error.PermissionError("The provided key does not have access to account 'acct_gone'"),
            stripe.error.InvalidRequestError("No such account: 'acct_gone'", param="account"),
        ],
        ids=["permission_error", "invalid_request_error"],
    )
    @patch("stripe.Account.retrieve")
    def test_flags_account_as_not_connected(
        self,
        mock_stripe_retrieve: Mock,
        error: stripe.error.StripeError,
        connected_organization: Organization,
    ) -> None:
        """An inaccessible account returns ``None`` and resets the connection flags."""
        # Arrange
        mock_stripe_retrieve.side_effect = error

        # Act
        result = sync_account_status(connected_organization)

        # Assert
        assert result is None
        connected_organization.refresh_from_db()
        assert connected_organization.stripe_charges_enabled is False
        assert connected_organization.stripe_details_submitted is False
        assert connected_organization.is_stripe_connected is False
        # The ID is kept: clearing it would be irreversible if the platform key is
        # misconfigured — a superuser unlinks it from the admin instead.
        assert connected_organization.stripe_account_id == "acct_gone"

    @patch("stripe.Account.retrieve")
    def test_verify_account_returns_organization_without_billing_autofill(
        self,
        mock_stripe_retrieve: Mock,
        connected_organization: Organization,
    ) -> None:
        """``stripe_verify_account`` degrades gracefully instead of raising."""
        # Arrange
        mock_stripe_retrieve.side_effect = stripe.error.PermissionError("no access")

        # Act
        result = stripe_service.stripe_verify_account(connected_organization)

        # Assert
        assert result is connected_organization
        assert result.stripe_charges_enabled is False
        assert result.stripe_details_submitted is False
        assert result.billing_address == ""

    @patch("stripe.Account.retrieve")
    def test_other_stripe_errors_still_propagate(
        self,
        mock_stripe_retrieve: Mock,
        connected_organization: Organization,
    ) -> None:
        """Unexpected Stripe failures must not be swallowed."""
        # Arrange
        mock_stripe_retrieve.side_effect = stripe.error.APIError("boom")

        # Act & Assert
        with pytest.raises(stripe.error.APIError):
            sync_account_status(connected_organization)


class TestVerifyAccountStructuredAddress:
    """``stripe_verify_account`` pre-fills the structured billing address from Stripe."""

    _ADDRESS = {
        "line1": "Hauptstrasse 1",
        "line2": "Top 2",
        "postal_code": "1010",
        "city": "Wien",
        "state": "W",
        "country": "at",
    }

    @staticmethod
    def _account(**extra: t.Any) -> stripe.Account:
        return stripe.Account.construct_from(
            {"id": "acct_1", "charges_enabled": True, "details_submitted": True, **extra}, "k"
        )

    @patch("stripe.Account.retrieve")
    def test_verify_fills_structured_address_from_company(
        self, mock_retrieve: Mock, organization: Organization
    ) -> None:
        """``company.address`` fills the six structured fields; country is uppercased."""
        mock_retrieve.return_value = self._account(company={"address": self._ADDRESS})
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert result.billing_address_line1 == "Hauptstrasse 1"
        assert result.billing_address_line2 == "Top 2"
        assert result.billing_postal_code == "1010"
        assert result.billing_city == "Wien"
        assert result.billing_subdivision == "W"
        assert result.billing_country_code == "AT"
        assert "Hauptstrasse 1" in result.billing_address  # legacy text fill unchanged

    def test_postal_address_from_stripe_strips_whitespace(self) -> None:
        """Padded Stripe values come back stripped, country uppercased."""
        from events.service.stripe_address_service import postal_address_from_stripe

        address = postal_address_from_stripe(
            {
                "company": {
                    "address": {
                        "line1": " Hauptstrasse 1 ",
                        "line2": "  ",
                        "postal_code": " 1010",
                        "city": "Wien ",
                        "state": " W ",
                        "country": " at ",
                    }
                }
            }
        )

        assert (address.line1, address.line2, address.postal_code, address.city, address.subdivision) == (
            "Hauptstrasse 1",
            "",
            "1010",
            "Wien",
            "W",
        )
        assert address.country_code == "AT"

    @patch("stripe.Account.retrieve")
    def test_verify_uses_individual_address_when_no_company(
        self, mock_retrieve: Mock, organization: Organization
    ) -> None:
        """``individual.address`` is the fallback when ``company`` has none."""
        mock_retrieve.return_value = self._account(company=None, individual={"address": self._ADDRESS})
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert result.billing_city == "Wien"
        assert result.billing_country_code == "AT"

    @patch("stripe.Account.retrieve")
    def test_verify_without_address_leaves_fields_empty(self, mock_retrieve: Mock, organization: Organization) -> None:
        """No address at all leaves every structured field blank."""
        mock_retrieve.return_value = self._account()
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert result.billing_postal_address().is_empty

    @patch("stripe.Account.retrieve")
    def test_verify_never_overwrites_existing_structured_address(
        self, mock_retrieve: Mock, organization: Organization
    ) -> None:
        """An organizer-entered structured address wins over Stripe."""
        mock_retrieve.return_value = self._account(company={"address": self._ADDRESS})
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production
        organization.billing_address_line1 = "Mine 5"
        organization.billing_city = "Graz"
        organization.save()

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert result.billing_address_line1 == "Mine 5"
        assert result.billing_city == "Graz"
        assert result.billing_postal_code == ""

    @patch("stripe.Account.retrieve")
    def test_verify_never_overwrites_partial_manual_address(
        self, mock_retrieve: Mock, organization: Organization
    ) -> None:
        """A hand-entered postal code/city without line 1 is not wiped by the Stripe fill."""
        mock_retrieve.return_value = self._account(company={"address": self._ADDRESS})
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production
        organization.billing_postal_code = "8010"
        organization.billing_city = "Graz"
        organization.save()

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert (result.billing_address_line1, result.billing_postal_code, result.billing_city) == ("", "8010", "Graz")
        assert result.billing_country_code == ""

    @patch("stripe.Account.retrieve")
    def test_verify_skips_structured_fill_when_a_value_is_too_long(
        self, mock_retrieve: Mock, organization: Organization
    ) -> None:
        """An over-long Stripe value must not 400 the verify: structured fill skipped, legacy fill kept."""
        address = {**self._ADDRESS, "postal_code": "P" * 30}
        mock_retrieve.return_value = self._account(company={"address": address})
        organization.stripe_account_id = "acct_1"
        organization.save(update_fields=["stripe_account_id"])  # the row holds the account, as in production

        result = stripe_service.stripe_verify_account(organization)

        result.refresh_from_db()
        assert result.billing_postal_address().is_empty
        assert "Hauptstrasse 1" in result.billing_address  # legacy text fill still happens

    def test_postal_address_from_stripe_prefers_source_with_line1(self) -> None:
        """A country-only company address does not shadow a full individual address."""
        from events.service.stripe_address_service import postal_address_from_stripe

        address = postal_address_from_stripe(
            {"company": {"address": {"country": "AT"}}, "individual": {"address": self._ADDRESS}}
        )

        assert address.line1 == "Hauptstrasse 1"
        assert address.country_code == "AT"

    def test_postal_address_from_stripe_falls_back_to_first_non_empty_without_line1(self) -> None:
        from events.service.stripe_address_service import postal_address_from_stripe

        address = postal_address_from_stripe(
            {"company": {"address": {"country": "AT"}}, "individual": {"address": {"city": "Graz"}}}
        )

        assert (address.line1, address.city, address.country_code) == ("", "", "AT")
