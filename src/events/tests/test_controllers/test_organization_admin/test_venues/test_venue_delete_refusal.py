"""Deleting a venue is refused when a seat is referenced by a ticket or held (#1762)."""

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
def venue_with_seat(organization: Organization) -> tuple[Venue, VenueSector, VenueSeat]:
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


def _delete(client: Client, organization: Organization, venue: Venue) -> t.Any:
    url = reverse("api:delete_organization_venue", kwargs={"slug": organization.slug, "venue_id": venue.id})
    return client.delete(url)


@pytest.mark.parametrize("ticket_status", [Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.CANCELLED])
def test_delete_venue_refused_with_ticket_on_seat(
    organization_owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
    venue_with_seat: tuple[Venue, VenueSector, VenueSeat],
    ticket_status: Ticket.TicketStatus,
) -> None:
    """A ticket of any status on a seat blocks the venue delete; the ticket keeps its seat."""
    venue, sector, seat = venue_with_seat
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

    response = _delete(organization_owner_client, organization, venue)

    assert response.status_code == 400
    assert "decommission" in response.json()["detail"].lower()
    assert Venue.objects.filter(pk=venue.pk).exists()
    ticket.refresh_from_db()
    assert ticket.seat_id == seat.id


def test_delete_venue_refused_with_active_hold(
    organization_owner_client: Client,
    organization: Organization,
    venue_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """An unexpired hold on a seat blocks the venue delete."""
    venue, sector, seat = venue_with_seat
    SeatHold.objects.create(
        event=_event(organization),
        seat=seat,
        guest_session="guest-session",
        acquired_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=10),
    )

    response = _delete(organization_owner_client, organization, venue)

    assert response.status_code == 400
    assert Venue.objects.filter(pk=venue.pk).exists()
    assert VenueSeat.objects.filter(pk=seat.pk).exists()


def test_delete_venue_allowed_with_expired_hold(
    organization_owner_client: Client,
    organization: Organization,
    venue_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """An expired hold does not block."""
    venue, sector, seat = venue_with_seat
    SeatHold.objects.create(
        event=_event(organization),
        seat=seat,
        guest_session="guest-session",
        acquired_at=timezone.now() - timedelta(hours=1),
        expires_at=timezone.now() - timedelta(minutes=30),
    )

    response = _delete(organization_owner_client, organization, venue)

    assert response.status_code == 204


def test_delete_venue_allowed_when_free(
    organization_owner_client: Client,
    organization: Organization,
    venue_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """A venue whose seats are unused is deleted with its sectors and seats."""
    venue, sector, seat = venue_with_seat

    response = _delete(organization_owner_client, organization, venue)

    assert response.status_code == 204
    assert not Venue.objects.filter(pk=venue.pk).exists()
    assert not VenueSector.objects.filter(pk=sector.pk).exists()
    assert not VenueSeat.objects.filter(pk=seat.pk).exists()


def test_delete_venue_unlinks_tiers_and_events(
    organization_owner_client: Client,
    organization: Organization,
    venue_with_seat: tuple[Venue, VenueSector, VenueSeat],
) -> None:
    """Tiers and events that point at the venue or its sector are kept; their links become NULL."""
    venue, sector, _seat = venue_with_seat
    event = _event(organization)
    event.venue = venue
    event.save(update_fields=["venue"])
    tier = TicketTier.objects.create(event=event, name="General", price=50, venue=venue, sector=sector)

    response = _delete(organization_owner_client, organization, venue)

    assert response.status_code == 204
    tier.refresh_from_db()
    event.refresh_from_db()
    assert tier.venue_id is None
    assert tier.sector_id is None
    assert event.venue_id is None
