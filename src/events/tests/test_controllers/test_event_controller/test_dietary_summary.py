"""Tests for GET /events/{event_id}/dietary-summary endpoint."""

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import (
    Event,
)

pytestmark = pytest.mark.django_db


def test_get_dietary_summary_empty_event(
    organization_owner_client: Client,
    event: Event,
) -> None:
    """Test dietary summary for event with no attendees."""
    url = reverse("api:event_dietary_summary", args=[event.id])
    response = organization_owner_client.get(url)

    assert response.status_code == 200
    data = response.json()
    assert data["restrictions"] == []
    assert data["preferences"] == []
