"""A venue or sector deleted before the link write answers 404, not a 500 (#1814).

Each test deletes the row after the caller loaded it, then calls the writer. A concurrent delete that commits before
the lock does the same. The writers lock the linked row first (``venue_service.lock_venue_link``), find it gone, and
answer 404 before anything is written. A row of another organization counts as missing.
"""

import pytest
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, TicketTier, Venue, VenueSector
from events.schema import EventCreateSchema, EventEditSchema, TicketTierCreateSchema, TicketTierUpdateSchema
from events.service import event_update_service, ticket_service

pytestmark = pytest.mark.django_db

MESSAGE = "The selected venue or sector does not exist."


@pytest.fixture
def venue(organization: Organization) -> Venue:
    """A venue of the event's organization."""
    return Venue.objects.create(organization=organization, name="Link Venue", capacity=100)


@pytest.fixture
def sector(venue: Venue) -> VenueSector:
    """A sector of ``venue``."""
    return VenueSector.objects.create(venue=venue, name="Floor", capacity=10)


@pytest.fixture
def foreign_venue(nonmember_user: RevelUser) -> Venue:
    """A venue that belongs to another organization."""
    other_org = Organization.objects.create(name="Other Org", slug="other-org", owner=nonmember_user)
    return Venue.objects.create(organization=other_org, name="Foreign", capacity=10)


def _assert_missing(exc: pytest.ExceptionInfo[HttpError]) -> None:
    assert exc.value.status_code == 404
    assert MESSAGE in str(exc.value.message)


def test_update_ticket_tier_with_deleted_sector_answers_404(event_ticket_tier: TicketTier, sector: VenueSector) -> None:
    """A sector deleted before the save: 404, and the tier keeps its old link."""
    sector_id = sector.pk
    VenueSector.objects.filter(pk=sector_id).delete()

    with pytest.raises(HttpError) as exc:
        ticket_service.update_ticket_tier(
            event_ticket_tier, TicketTierUpdateSchema.model_validate({"sector_id": sector_id})
        )

    _assert_missing(exc)
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.sector_id is None


def test_update_ticket_tier_with_deleted_venue_answers_404(event_ticket_tier: TicketTier, venue: Venue) -> None:
    """A venue deleted before the save: 404, and the tier keeps its old link."""
    venue_id = venue.pk
    Venue.objects.filter(pk=venue_id).delete()

    with pytest.raises(HttpError) as exc:
        ticket_service.update_ticket_tier(
            event_ticket_tier, TicketTierUpdateSchema.model_validate({"venue_id": venue_id})
        )

    _assert_missing(exc)
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.venue_id is None


def test_update_ticket_tier_with_foreign_org_venue_answers_404(
    event_ticket_tier: TicketTier, foreign_venue: Venue
) -> None:
    """The lock is scoped to the tier's organization: another organization's venue counts as missing."""
    with pytest.raises(HttpError) as exc:
        ticket_service.update_ticket_tier(
            event_ticket_tier, TicketTierUpdateSchema.model_validate({"venue_id": foreign_venue.pk})
        )

    _assert_missing(exc)
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.venue_id is None


def test_update_ticket_tier_with_foreign_org_sector_answers_404(
    event_ticket_tier: TicketTier, foreign_venue: Venue
) -> None:
    """Same scoping for a sector of another organization's venue."""
    foreign_sector = VenueSector.objects.create(venue=foreign_venue, name="Foreign floor", capacity=5)

    with pytest.raises(HttpError) as exc:
        ticket_service.update_ticket_tier(
            event_ticket_tier, TicketTierUpdateSchema.model_validate({"sector_id": foreign_sector.pk})
        )

    _assert_missing(exc)
    event_ticket_tier.refresh_from_db()
    assert event_ticket_tier.sector_id is None


def test_create_ticket_tier_with_deleted_sector_answers_404(event: Event, sector: VenueSector) -> None:
    """A sector deleted before the insert: 404, and no tier is created."""
    sector_id = sector.pk
    VenueSector.objects.filter(pk=sector_id).delete()
    before = TicketTier.objects.filter(event=event).count()

    with pytest.raises(HttpError) as exc:
        ticket_service.create_ticket_tier(
            event, TicketTierCreateSchema.model_validate({"name": "Linked", "sector_id": sector_id})
        )

    _assert_missing(exc)
    assert TicketTier.objects.filter(event=event).count() == before
    assert not TicketTier.objects.filter(event=event, name="Linked").exists()


def test_update_event_with_deleted_venue_answers_404(event: Event, venue: Venue) -> None:
    """A venue deleted before the event save: 404, and the event keeps its old venue."""
    venue_id = venue.pk
    Venue.objects.filter(pk=venue_id).delete()
    payload = EventEditSchema.model_validate({"visibility": event.visibility, "venue_id": str(venue_id)})

    with pytest.raises(HttpError) as exc:
        event_update_service.update_event(event, payload)

    _assert_missing(exc)
    event.refresh_from_db()
    assert event.venue_id is None


def test_create_event_with_deleted_venue_answers_404(organization: Organization, venue: Venue) -> None:
    """A venue deleted before the insert: 404, and no event is created."""
    venue_id = venue.pk
    Venue.objects.filter(pk=venue_id).delete()
    before = Event.objects.count()
    payload = EventCreateSchema.model_validate(
        {"name": "Venue Event", "start": "2099-01-01T10:00:00Z", "venue_id": str(venue_id)}
    )

    with pytest.raises(HttpError) as exc:
        event_update_service.create_event(organization, payload)

    _assert_missing(exc)
    assert Event.objects.count() == before
    assert not Event.objects.filter(name="Venue Event").exists()


def test_update_event_with_live_venue_still_links(event: Event, venue: Venue) -> None:
    """Control: the lock does not break the happy path."""
    payload = EventEditSchema.model_validate({"visibility": event.visibility, "venue_id": str(venue.pk)})

    event_update_service.update_event(event, payload)

    event.refresh_from_db()
    assert event.venue_id == venue.pk
