"""A cart sector deleted before the sector lock answers 409, not a ``KeyError`` (#1810)."""

import pytest
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier, Venue, VenueSector
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService
from events.service.batch_ticket_service.context import CartGroup
from events.tests.test_service.test_batch_ticket_service.test_sector_capacity_aggregation import make_ga_tier

pytestmark = pytest.mark.django_db


@pytest.fixture
def sector(organization: Organization) -> VenueSector:
    """A venue sector with room for 8 tickets."""
    venue = Venue.objects.create(organization=organization, name="Delete Venue", capacity=100)
    return VenueSector.objects.create(venue=venue, name="Floor", capacity=8)


def test_deleted_sector_answers_409_and_writes_nothing(
    batch_event: Event, sector: VenueSector, batch_user: RevelUser
) -> None:
    """The cart holds a stale tier that names a sector deleted before the lock."""
    tier = make_ga_tier(batch_event, sector, "Tier A")
    groups = [CartGroup(tier=tier, items=[TicketPurchaseItem(guest_name="A0")])]
    service = BatchTicketService(batch_event, user=batch_user, groups=groups)
    sector_id = sector.pk
    VenueSector.objects.filter(pk=sector_id).delete()

    with pytest.raises(HttpError) as exc:
        service.assert_sector_capacities(groups)

    assert exc.value.status_code == 409
    assert "The seating changed" in str(exc.value.message)
    assert not VenueSector.objects.filter(pk=sector_id).exists()
    assert Ticket.objects.count() == 0
    assert TicketTier.objects.filter(pk=tier.pk, sector__isnull=True).exists()
