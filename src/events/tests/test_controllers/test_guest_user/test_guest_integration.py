"""Tests for complete guest user flows and integration scenarios.

- End-to-end integration tests
- Duplicate action handling
"""

import re
import typing as t
from unittest.mock import Mock, patch

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP, Ticket, TicketTier
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db


class TestGuestFlowIntegration:
    """Test complete guest user flows from start to finish.

    The guest RSVP / non-online ticket flows schedule the confirmation email via
    ``transaction.on_commit``. These tests wrap the initiating request in
    ``django_capture_on_commit_callbacks(execute=True)`` so that callback fires
    (sending the email) while keeping the default rolled-back transaction — using
    ``transaction=True`` instead would also commit the ``guest_event`` fixture's
    event-open notification, polluting ``mail.outbox``.
    """

    def test_complete_ticket_flow_end_to_end(
        self, guest_event_with_tickets: Event, free_tier: TicketTier, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """Test complete ticket flow: initiate -> receive email -> confirm -> verify ticket."""
        from django.core import mail

        # Step 1: Initiate ticket purchase
        client = Client()
        url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.pk})
        payload = {
            "email": "ticketflow@example.com",
            "first_name": "Ticket",
            "last_name": "Flow",
            "tickets": [{"guest_name": "Ticket Flow"}],
        }
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(url, data=to_cart(free_tier.pk, payload), content_type="application/json")
        assert response.status_code == 200

        # Step 2: Verify email was sent and extract token
        assert len(mail.outbox) == 1
        email_body = mail.outbox[0].body
        token_match = re.search(r"token=([^&\s]+)", str(email_body))
        assert token_match is not None
        token = token_match.group(1)

        # Step 3: Confirm ticket using token
        confirm_url = reverse("api:confirm_guest_action")
        confirm_response = client.post(confirm_url, data={"token": token}, content_type="application/json")
        assert confirm_response.status_code == 200

        # Step 4: Verify ticket was created
        user = RevelUser.objects.get(email="ticketflow@example.com")
        ticket = Ticket.objects.get(user=user, event=guest_event_with_tickets)
        assert ticket.tier == free_tier
        assert ticket.status == Ticket.TicketStatus.ACTIVE
        assert ticket.guest_name == "Ticket Flow"

        # Note: Testing password reset conversion is accounts functionality,
        # not guest endpoint functionality. The guest user and RSVP have been
        # successfully created, which is what we're testing here.


class TestGuestDuplicateActions:
    """Test handling of duplicate guest actions.

    The guest RSVP / non-online ticket flows schedule the confirmation email via
    ``transaction.on_commit``. Tests that assert the dispatch wrap the initiating
    request in ``django_capture_on_commit_callbacks(execute=True)`` so the
    callback fires under the default rolled-back transaction (avoiding the
    ``mail.outbox`` pollution that ``transaction=True`` would cause by also
    committing the ``guest_event`` fixture's event-open notification).
    """

    @patch("events.tasks.send_guest_ticket_confirmation.delay")
    def test_guest_initiates_ticket_purchase_twice(
        self,
        mock_send_email: Mock,
        guest_event_with_tickets: Event,
        free_tier: TicketTier,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        """Test that initiating ticket purchase twice before confirming works."""
        # First attempt
        client = Client()
        url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.pk})
        payload = {
            "email": "dupticket@example.com",
            "first_name": "Dup",
            "last_name": "Ticket",
            "tickets": [{"guest_name": "Dup Ticket"}],
        }
        with django_capture_on_commit_callbacks(execute=True):
            response1 = client.post(url, data=to_cart(free_tier.pk, payload), content_type="application/json")
        assert response1.status_code == 200

        # Second attempt
        with django_capture_on_commit_callbacks(execute=True):
            response2 = client.post(url, data=to_cart(free_tier.pk, payload), content_type="application/json")
        assert response2.status_code == 200

        # Assert: Both attempts succeeded (new tokens generated)
        assert mock_send_email.call_count == 2

    def test_guest_changes_rsvp_answer(
        self, guest_event: Event, existing_guest_user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        """Test that guest can change RSVP answer by initiating new RSVP."""
        from django.core import mail

        # First RSVP: YES
        client = Client()
        url = reverse("api:guest_rsvp", kwargs={"event_id": guest_event.pk, "answer": "yes"})
        payload = {
            "email": existing_guest_user.email,
            "first_name": existing_guest_user.first_name,
            "last_name": existing_guest_user.last_name,
        }
        with django_capture_on_commit_callbacks(execute=True):
            response1 = client.post(url, data=payload, content_type="application/json")
        assert response1.status_code == 200

        # Extract and confirm first token
        token_match1 = re.search(r"token=([^&\s]+)", str(mail.outbox[0].body))
        assert token_match1 is not None
        token1 = token_match1.group(1)

        confirm_url = reverse("api:confirm_guest_action")
        client.post(confirm_url, data={"token": token1}, content_type="application/json")

        # Verify first RSVP
        rsvp = EventRSVP.objects.get(user=existing_guest_user, event=guest_event)
        assert rsvp.status == EventRSVP.RsvpStatus.YES

        # Second RSVP: MAYBE (different answer)
        mail.outbox.clear()
        url2 = reverse("api:guest_rsvp", kwargs={"event_id": guest_event.pk, "answer": "maybe"})
        with django_capture_on_commit_callbacks(execute=True):
            response2 = client.post(url2, data=payload, content_type="application/json")
        assert response2.status_code == 200

        # Extract and confirm second token
        token_match2 = re.search(r"token=([^&\s]+)", str(mail.outbox[0].body))
        assert token_match2 is not None
        token2 = token_match2.group(1)

        client.post(confirm_url, data={"token": token2}, content_type="application/json")

        # Verify RSVP was updated
        rsvp.refresh_from_db()
        assert rsvp.status == EventRSVP.RsvpStatus.MAYBE
