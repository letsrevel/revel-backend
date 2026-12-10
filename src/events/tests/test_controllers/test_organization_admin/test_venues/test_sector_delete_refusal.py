"""Deleting a sector is refused when a seat is referenced by a ticket or held (#1762)."""

import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, SeatHold, Ticket, TicketTier, Venue, VenueSeat, VenueSector

pytestmark = pytest.mark.django_db


@pytest.fixture
def sector_with_seat(organization: Organization) -> tuple[Venue, VenueSector, VenueSeat]:
    venue = Venue.objects.create(organization=organization, name="Theater")
    sector = VenueSector.objects.create(venue=venue, name="Orchestra")
    seat = VenueSeat.objects.create(sector=sector, label="A1")
    return venue, sector, seat


def _event(organization: Organization) -> Event:
    return Event.objects.create(
        organization=organization,
        name="Concert",
        start=timezone.now() + timedelta(days=7),
        end=timezone.now() + timedelta(days=7, hours=3),
        status=Event.EventStatus.OPEN,
    )


def _delete(client: Client, organization: Organization, venue: Venue, sector: VenueSector) -> t.Any:
    url = reverse(
        "api:delete_venue_sector",
        kwargs={"slug": organization.slug, "venue_id": venue.id, "sector_id": sector.id},
    )
    return client.delete(url)


@pytest.mark.parametrize("ticket_status", [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CANCELLED])
def test_delete_sector_refused_with_ticket_on_seat(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
    sector_with_seat: tuple[Venue, VenueSector, VenueSeat],
    ticket_status: Ticket.TicketStatus,
) -> None:
    """A ticket of any status on a seat blocks the sector delete; the ticket keeps its seat."""
    venue, sector, seat = sector_with_seat
    event = _event(organization)
    tier = TicketTier.objects.create(event=event, name="General", price=50)
    ticket = Ticket.objects.create(
        guest_name="Guest",
        event=event,
        user=organization_owner_user,
        tier=tier,
        seat=seat,
        sector=sector,
        venue=venue,
        status=ticket_status,
    )

    response = _delete(organization_owner_client, organization, venue, sector)

    assert response.status_code == 400
    assert "decommission" in response.json()["detail"].lower()
    assert VenueSector.objects.filter(pk=sector.pk).exists()
    ticket.refresh_from_db()
    assert ticket.seat_id == seat.id


def test_delete_sector_refused_with_active_hold(
    organization_owner_client: Client,
    organization: Organization,
    sector_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """An unexpired hold on a seat blocks the sector delete."""
    venue, sector, seat = sector_with_seat
    SeatHold.objects.create(
        event=_event(organization),
        seat=seat,
        guest_session="guest-session",
        acquired_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=10),
    )

    response = _delete(organization_owner_client, organization, venue, sector)

    assert response.status_code == 400
    assert VenueSector.objects.filter(pk=sector.pk).exists()
    assert VenueSeat.objects.filter(pk=seat.pk).exists()


def test_delete_sector_allowed_with_expired_hold(
    organization_owner_client: Client,
    organization: Organization,
    sector_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """An expired hold does not block."""
    venue, sector, seat = sector_with_seat
    SeatHold.objects.create(
        event=_event(organization),
        seat=seat,
        guest_session="guest-session",
        acquired_at=timezone.now() - timedelta(hours=1),
        expires_at=timezone.now() - timedelta(minutes=30),
    )

    response = _delete(organization_owner_client, organization, venue, sector)

    assert response.status_code == 204


def test_delete_sector_allowed_when_free(
    organization_owner_client: Client,
    organization: Organization,
    sector_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """A sector whose seats are unused is deleted with its seats."""
    venue, sector, seat = sector_with_seat

    response = _delete(organization_owner_client, organization, venue, sector)

    assert response.status_code == 204
    assert not VenueSector.objects.filter(pk=sector.pk).exists()
    assert not VenueSeat.objects.filter(pk=seat.pk).exists()


def test_delete_sector_unlinks_tiers(
    organization_owner_client: Client,
    organization: Organization,
    sector_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """A tier linked to the sector is kept; its sector becomes NULL and the venue and event links stay."""
    venue, sector, _seat = sector_with_seat
    event = _event(organization)
    event.venue = venue
    event.save(update_fields=["venue"])
    tier = TicketTier.objects.create(event=event, name="General", price=50, venue=venue, sector=sector)

    response = _delete(organization_owner_client, organization, venue, sector)

    assert response.status_code == 204
    tier.refresh_from_db()
    event.refresh_from_db()
    assert tier.sector_id is None
    assert tier.venue_id == venue.id
    assert event.venue_id == venue.id
