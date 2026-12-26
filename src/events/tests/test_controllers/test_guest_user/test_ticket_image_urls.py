"""Thumbnail URLs in the routes that nest a built ticket or event series."""

import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events import schema
from events.models import Event, EventSeries, EventSeriesFollow, Organization, Ticket, TicketTier
from events.service import guest as guest_service
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db

IMAGE_FIELDS = {
    "logo_thumbnail_url": ("logo_thumbnail", "logos/e/thumb.jpg"),
    "cover_art_thumbnail_url": ("cover_art_thumbnail", "cover-art/e/thumb.jpg"),
    "cover_art_social_url": ("cover_art_social", "cover-art/e/social.jpg"),
}


def _store_images(event: Event) -> None:
    # A plain update: a save would start the thumbnail task, which needs a real image file.
    Event.objects.filter(pk=event.pk).update(**dict(IMAGE_FIELDS.values()))


def _assert_images(ticket_data: dict[str, t.Any]) -> None:
    for field, (_, path) in IMAGE_FIELDS.items():
        assert ticket_data["event"][field] is not None, field
        assert path in ticket_data["event"][field], field


def _auth_client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def test_my_status_has_event_thumbnails(
    guest_event_with_tickets: Event, free_tier: TicketTier, existing_guest_user: RevelUser
) -> None:
    _store_images(guest_event_with_tickets)
    Ticket.objects.create(event=guest_event_with_tickets, user=existing_guest_user, tier=free_tier, guest_name="G")

    url = reverse("api:get_my_event_status", kwargs={"event_id": guest_event_with_tickets.id})
    response = _auth_client(existing_guest_user).get(url)

    assert response.status_code == 200, response.content
    _assert_images(response.json()["tickets"][0])


def test_checkout_has_event_thumbnails(
    guest_event_with_tickets: Event, free_tier: TicketTier, existing_guest_user: RevelUser
) -> None:
    _store_images(guest_event_with_tickets)

    url = reverse("api:multi_tier_checkout", kwargs={"event_id": guest_event_with_tickets.id})
    response = _auth_client(existing_guest_user).post(
        url, data=to_cart(free_tier, tickets=[{"guest_name": "G"}]), content_type="application/json"
    )

    assert response.status_code == 200, response.content
    _assert_images(response.json()["tickets"][0])


def test_guest_confirm_has_event_thumbnails(
    guest_event_with_tickets: Event, free_tier: TicketTier, existing_guest_user: RevelUser
) -> None:
    _store_images(guest_event_with_tickets)
    token = guest_service.create_guest_ticket_token(
        existing_guest_user,
        guest_event_with_tickets.id,
        free_tier.id,
        [schema.TicketPurchaseItem(guest_name="G")],
    )

    response = Client().post(
        reverse("api:confirm_guest_action"), data={"token": token}, content_type="application/json"
    )

    assert response.status_code == 200, response.content
    _assert_images(response.json()["tickets"][0])


def test_series_follow_status_has_thumbnails(organization: Organization, existing_guest_user: RevelUser) -> None:
    series = EventSeries.objects.create(organization=organization, name="S", slug="s")
    EventSeriesFollow.objects.create(user=existing_guest_user, event_series=series)
    EventSeries.objects.filter(pk=series.pk).update(**dict(IMAGE_FIELDS.values()))

    url = reverse("api:get_event_series_follow_status", kwargs={"series_id": series.id})
    response = _auth_client(existing_guest_user).get(url)

    assert response.status_code == 200, response.content
    series_data = response.json()["follow"]["event_series"]
    for field, (_, path) in IMAGE_FIELDS.items():
        assert series_data[field] is not None, field
        assert path in series_data[field], field
