"""A group tier and an open waitlist exclude each other, in both directions (#1770)."""

import json
import typing as t
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.test.client import Client
from django.urls import reverse

from events.models import Event, TicketTier

pytestmark = pytest.mark.django_db

TIER_BODY: dict[str, t.Any] = {
    "name": "Group",
    "price": "10.00",
    "currency": "EUR",
    "payment_method": "offline",
    "total_quantity": 20,
}


@pytest.fixture
def event(event: Event) -> Event:
    """An event without the default cap of one ticket per user, which would refuse every group tier."""
    Event.objects.filter(pk=event.pk).update(max_tickets_per_user=None)
    event.refresh_from_db()
    return event


def _set_waitlist(event: Event, *, open_: bool) -> None:
    Event.objects.filter(pk=event.pk).update(waitlist_open=open_)


def _group_tier(event: Event, size: int = 4) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name="G",
        price=Decimal("10.00"),
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        people_per_ticket=size,
        total_quantity=20,
    )


def _post_tier(client: Client, event: Event, size: int) -> t.Any:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    body = {**TIER_BODY, "people_per_ticket": size}
    return client.post(url, data=json.dumps(body), content_type="application/json")


def _patch_waitlist(client: Client, event: Event, body: dict[str, t.Any]) -> t.Any:
    url = reverse("api:update_waitlist_settings", kwargs={"event_id": event.pk})
    return client.patch(url, data=json.dumps(body), content_type="application/json")


def test_group_tier_refused_when_waitlist_open(organization_owner_client: Client, event: Event) -> None:
    _set_waitlist(event, open_=True)
    response = _post_tier(organization_owner_client, event, 4)
    assert response.status_code == 400, response.content
    assert "Waitlists are not supported yet" in response.content.decode()
    assert not TicketTier.objects.filter(event=event, people_per_ticket=4).exists()


def test_existing_tier_cannot_become_a_group_when_waitlist_open(event: Event) -> None:
    tier = TicketTier.objects.create(
        event=event, name="S", price=Decimal("10"), payment_method=TicketTier.PaymentMethod.OFFLINE, total_quantity=20
    )
    _set_waitlist(event, open_=True)
    tier.people_per_ticket = 4
    with pytest.raises(ValidationError) as exc_info:
        tier.save()
    assert "people_per_ticket" in exc_info.value.message_dict


def test_single_tier_still_works_when_waitlist_open(organization_owner_client: Client, event: Event) -> None:
    _set_waitlist(event, open_=True)
    assert _post_tier(organization_owner_client, event, 1).status_code == 200


def test_group_tier_works_when_waitlist_closed(organization_owner_client: Client, event: Event) -> None:
    assert _post_tier(organization_owner_client, event, 4).status_code == 200


def test_waitlist_settings_refuses_opening_with_a_group_tier(organization_owner_client: Client, event: Event) -> None:
    """The PATCH saves with ``update_fields``; ``clean()`` must still run."""
    _group_tier(event)
    response = _patch_waitlist(organization_owner_client, event, {"waitlist_open": True})
    assert response.status_code == 400, response.content
    assert "Waitlists are not supported yet" in response.content.decode()
    event.refresh_from_db()
    assert event.waitlist_open is False


def test_waitlist_settings_other_fields_work_with_a_group_tier(organization_owner_client: Client, event: Event) -> None:
    _group_tier(event)
    assert _patch_waitlist(organization_owner_client, event, {"waitlist_batch_size": 3}).status_code == 200


def test_waitlist_can_open_with_only_single_tiers(organization_owner_client: Client, event: Event) -> None:
    TicketTier.objects.create(
        event=event, name="S", price=Decimal("10"), payment_method=TicketTier.PaymentMethod.OFFLINE, total_quantity=20
    )
    assert _patch_waitlist(organization_owner_client, event, {"waitlist_open": True}).status_code == 200


def test_full_event_save_refuses_opening_with_a_group_tier(event: Event) -> None:
    _group_tier(event)
    event.waitlist_open = True
    with pytest.raises(ValidationError) as exc_info:
        event.save()  # the admin and every other full save
    assert "waitlist_open" in exc_info.value.message_dict
