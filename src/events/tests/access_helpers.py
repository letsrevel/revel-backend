"""Small builders for tests that check who may take part in an organization, through real HTTP calls."""

import itertools
import json
import typing as t
from datetime import timedelta
from decimal import Decimal

from django.http import HttpResponse
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier

_event_numbers = itertools.count(1)


def client_for(user: RevelUser) -> Client:
    """A client signed in as ``user``."""
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def call(client: Client, method: str, url_name: str, payload: t.Any = None, **url_kwargs: t.Any) -> HttpResponse:
    """Call an API route by its url name with a JSON body."""
    return t.cast(
        HttpResponse,
        client.generic(
            method,
            reverse(f"api:{url_name}", kwargs=url_kwargs),
            data=json.dumps(payload if payload is not None else {}),
            content_type="application/json",
        ),
    )


def make_event(organization: Organization, **fields: t.Any) -> Event:
    """An open, public RSVP event next week without limits; ``fields`` override."""
    number = next(_event_numbers)
    start = timezone.now() + timedelta(days=7)
    defaults: dict[str, t.Any] = {
        "name": f"Access event {number}",
        "slug": f"access-event-{number}",
        "visibility": Event.Visibility.PUBLIC,
        "event_type": Event.EventType.PUBLIC,
        "status": Event.EventStatus.OPEN,
        "start": start,
        "end": start + timedelta(hours=3),
        "requires_ticket": False,
        "max_attendees": 0,
        "require_ticket_names": False,
    }
    event = Event.objects.create(organization=organization, **{**defaults, **fields})
    event.ticket_tiers.all().delete()
    return event


def make_free_tier(event: Event, **fields: t.Any) -> TicketTier:
    """A free ticket tier on sale."""
    defaults: dict[str, t.Any] = {
        "name": "Entry",
        "price": Decimal("0"),
        "payment_method": TicketTier.PaymentMethod.FREE,
    }
    return TicketTier.objects.create(event=event, **{**defaults, **fields})


def give_ticket(tier: TicketTier, user: RevelUser) -> Ticket:
    """An ACTIVE ticket for ``user``."""
    ticket = Ticket.objects.create(
        event=tier.event, tier=tier, user=user, guest_name="Holder", status=Ticket.TicketStatus.ACTIVE
    )
    TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=tier.quantity_sold + 1)
    return ticket


def cart(tier: TicketTier) -> dict[str, t.Any]:
    """A checkout body for one ticket of ``tier``."""
    return {"items": [{"tier_id": str(tier.pk), "tickets": [{"guest_name": "Holder"}]}]}


def set_member_status(owner: RevelUser, organization: Organization, user: RevelUser, status: str) -> None:
    """Change a member's status on the member page."""
    response = call(
        client_for(owner),
        "PUT",
        "update_organization_member",
        {"status": status},
        slug=organization.slug,
        user_id=user.pk,
    )
    assert response.status_code == 200, response.content
