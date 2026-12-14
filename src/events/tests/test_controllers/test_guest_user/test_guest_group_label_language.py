"""Guest checkout of a group tier (#1770): the tier label follows the guest's language, not the request's."""

from unittest.mock import Mock, patch

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event, TicketTier
from events.service.guest import get_or_create_guest_user
from events.tests.cart_helpers import to_cart


@pytest.mark.django_db(transaction=True)
@patch("events.tasks.send_guest_ticket_confirmation.delay")
def test_group_label_uses_the_guest_language(
    mock_send_email: Mock, guest_event_with_tickets: Event, free_tier: TicketTier
) -> None:
    """A returning German guest checking out from an English request gets a German label.

    ``transaction=True``: the confirmation is scheduled on commit.
    """
    guest_event_with_tickets.require_ticket_names = False
    guest_event_with_tickets.max_tickets_per_user = None
    guest_event_with_tickets.save(update_fields=["require_ticket_names", "max_tickets_per_user"])
    free_tier.people_per_ticket = 2
    free_tier.total_quantity = 100
    free_tier.save()
    guest = get_or_create_guest_user("returning@example.com")
    guest.language = "de"
    guest.save(update_fields=["language"])

    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.pk})
    response = Client(HTTP_ACCEPT_LANGUAGE="en").post(
        url,
        data=to_cart(free_tier.pk, {"email": "returning@example.com", "tickets": [{}, {}]}),
        content_type="application/json",
    )

    assert response.status_code == 200, response.content
    tier_name = mock_send_email.call_args.args[3]
    assert "Gruppenticket" in tier_name or "Gruppe" in tier_name, tier_name
