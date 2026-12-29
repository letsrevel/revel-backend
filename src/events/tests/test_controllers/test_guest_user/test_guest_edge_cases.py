"""Tests for edge cases and model defaults."""

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, Organization, TicketTier
from events.service import guest as guest_service
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db


class TestGuestUserEdgeCases:
    """Test edge cases for guest user functionality."""

    @patch("events.tasks.send_guest_rsvp_confirmation.delay")
    def test_empty_first_name(self, mock_send_email: Mock, guest_event: Event) -> None:
        """Names are optional on guest flows since #845: email alone is accepted."""
        # Arrange
        client = Client()
        url = reverse("api:guest_rsvp", kwargs={"event_id": guest_event.pk, "answer": "yes"})
        payload = {
            "email": "noname@example.com",
            "first_name": "",
            "last_name": "",
        }

        # Act
        response = client.post(url, data=payload, content_type="application/json")

        # Assert
        assert response.status_code == 200, response.content
        guest_user = RevelUser.objects.get(email="noname@example.com")
        assert guest_user.guest is True
        assert guest_user.first_name == "" and guest_user.last_name == ""

    def test_email_normalization(self, guest_event: Event) -> None:
        """Test that email is normalized to lowercase for case-insensitive matching."""
        # Create user with uppercase email
        user1 = guest_service.get_or_create_guest_user("test@EXAMPLE.com", "Test", "User")

        # Try to create with different case - should return same user
        user2 = guest_service.get_or_create_guest_user("test@example.com", "Test", "User")

        # Email should be normalized to lowercase
        assert user1.email == "test@example.com"
        assert user2.email == "test@example.com"
        # Should be the same user (case-insensitive match)
        assert user1.id == user2.id

    def test_pwyc_amount_exactly_at_min(self, guest_event_with_tickets: Event, pwyc_tier: TicketTier) -> None:
        """Test PWYC amount exactly at minimum is accepted."""
        # Arrange
        client = Client()
        url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.pk})
        payload = {
            "email": "minpwyc@example.com",
            "first_name": "Min",
            "last_name": "PWYC",
            "tickets": [{"guest_name": "Min PWYC"}],
            "price_per_ticket": str(pwyc_tier.pwyc_min),  # Exactly at minimum
        }

        # Act
        with patch("events.tasks.send_guest_ticket_confirmation.delay"):
            response = client.post(url, data=to_cart(pwyc_tier.pk, payload), content_type="application/json")

        # Assert
        assert response.status_code == 200

    def test_pwyc_amount_exactly_at_max(self, guest_event_with_tickets: Event, pwyc_tier: TicketTier) -> None:
        """Test PWYC amount exactly at maximum is accepted."""
        # Arrange
        client = Client()
        url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.pk})
        payload = {
            "email": "maxpwyc@example.com",
            "first_name": "Max",
            "last_name": "PWYC",
            "tickets": [{"guest_name": "Max PWYC"}],
            "price_per_ticket": str(pwyc_tier.pwyc_max),  # Exactly at maximum
        }

        # Act
        with patch("events.tasks.send_guest_ticket_confirmation.delay"):
            response = client.post(url, data=to_cart(pwyc_tier.pk, payload), content_type="application/json")

        # Assert
        assert response.status_code == 200


class TestGuestModelValidation:
    """Test model field constraints and defaults."""

    def test_event_can_attend_without_login_defaults_to_true(
        self, organization: Organization, next_week: datetime
    ) -> None:
        """Test that Event.can_attend_without_login field defaults to True."""
        event = Event.objects.create(
            organization=organization,
            name="Test Event",
            slug="test-event",
            event_type=Event.EventType.PUBLIC,
            start=next_week,
            end=next_week + timedelta(days=1),
        )
        assert event.can_attend_without_login is True
