"""The tier update route answers 404, not 500, when the linked sector is deleted before the save (#1814)."""

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event, Organization, TicketTier, Venue, VenueSector

pytestmark = pytest.mark.django_db


def test_update_ticket_tier_with_deleted_sector_answers_404(
    organization_owner_client: Client, event: Event, event_ticket_tier: TicketTier, organization: Organization
) -> None:
    """The PUT names a sector that no longer exists: 404 with the message, and the tier is unchanged."""
    venue = Venue.objects.create(organization=organization, name="Route Venue", capacity=50)
    sector = VenueSector.objects.create(venue=venue, name="Floor", capacity=10)
    sector_id = sector.pk
    VenueSector.objects.filter(pk=sector_id).delete()
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": event_ticket_tier.pk})

    response = organization_owner_client.put(
        url, data=orjson.dumps({"sector_id": str(sector_id)}), content_type="application/json"
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "The selected venue or sector does not exist."
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.sector_id is None
