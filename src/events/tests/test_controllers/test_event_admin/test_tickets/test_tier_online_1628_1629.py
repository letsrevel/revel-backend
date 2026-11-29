"""Tier update: the Stripe check runs only on a method change or a resume (#1628); ONLINE needs a price of 1+ (#1629).

An existing row that already breaks the minimum stays editable for other fields.
"""

import typing as t
from decimal import Decimal

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event, Organization, TicketTier

pytestmark = pytest.mark.django_db


def _connect_stripe(org: Organization) -> None:
    Organization.objects.filter(pk=org.pk).update(
        stripe_account_id="acct_1628",
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
        platform_fee_percent=Decimal("0.00"),
        platform_fee_fixed=Decimal("0.00"),
    )


def _online_tier(event: Event, price: str = "10.00", **extra: t.Any) -> TicketTier:
    """An ONLINE tier made with ``update()``, so that it exists in an organization without Stripe."""
    tier = TicketTier.objects.create(
        event=event, name="Online", price=Decimal("10.00"), payment_method=TicketTier.PaymentMethod.OFFLINE
    )
    TicketTier.objects.filter(pk=tier.pk).update(
        payment_method=TicketTier.PaymentMethod.ONLINE, price=Decimal(price), **extra
    )
    tier.refresh_from_db()
    return tier


def _put(client: Client, tier: TicketTier, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:update_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.pk})
    return client.put(url, data=orjson.dumps(payload), content_type="application/json")


def test_the_unchanged_online_method_is_no_stripe_check(organization_owner_client: Client, event: Event) -> None:
    tier = _online_tier(event)
    assert not event.organization.is_stripe_connected

    response = _put(organization_owner_client, tier, {"name": "Renamed", "payment_method": "online", "price": "10.00"})

    assert response.status_code == 200, response.content
    tier.refresh_from_db()
    assert tier.name == "Renamed"


def test_a_switch_to_online_without_stripe_is_refused(organization_owner_client: Client, event: Event) -> None:
    tier = TicketTier.objects.create(
        event=event, name="Offline", price=Decimal("10.00"), payment_method=TicketTier.PaymentMethod.OFFLINE
    )

    response = _put(organization_owner_client, tier, {"payment_method": "online", "price": "10.00"})

    assert response.status_code == 400
    tier.refresh_from_db()
    assert tier.payment_method == TicketTier.PaymentMethod.OFFLINE


def test_resuming_a_paused_online_tier_without_stripe_is_still_refused(
    organization_owner_client: Client, event: Event
) -> None:
    tier = _online_tier(event, sales_paused=True)

    response = _put(
        organization_owner_client, tier, {"sales_paused": False, "payment_method": "online", "price": "10.00"}
    )

    assert response.status_code == 400
    tier.refresh_from_db()
    assert tier.sales_paused is True


def test_a_price_below_the_minimum_on_an_online_tier_is_refused(
    organization_owner_client: Client, event: Event
) -> None:
    """The schema cannot see the stored method (its default is OFFLINE), so the service refuses."""
    _connect_stripe(event.organization)
    tier = _online_tier(event)

    response = _put(organization_owner_client, tier, {"price": "0.50"})

    assert response.status_code == 400
    assert "price" in orjson.dumps(response.json()).decode()
    tier.refresh_from_db()
    assert tier.price == Decimal("10.00")


def test_a_legacy_online_tier_below_the_minimum_stays_editable_for_other_fields(
    organization_owner_client: Client, event: Event
) -> None:
    _connect_stripe(event.organization)
    tier = _online_tier(event, price="0.50")

    response = _put(organization_owner_client, tier, {"name": "Renamed"})

    assert response.status_code == 200, response.content
    tier.refresh_from_db()
    assert (tier.name, tier.price) == ("Renamed", Decimal("0.50"))


def test_resuming_a_paused_online_tier_below_the_minimum_is_refused(
    organization_owner_client: Client, event: Event
) -> None:
    """Resuming is the put-on-sale gate (#945): a paused ONLINE tier below 1 (an Eventbrite import) stays off sale."""
    _connect_stripe(event.organization)
    tier = _online_tier(event, price="0.50", sales_paused=True)

    response = _put(organization_owner_client, tier, {"sales_paused": False})

    assert response.status_code == 400, response.content
    assert "Minimum price for ONLINE payments" in response.content.decode()
    tier.refresh_from_db()
    assert tier.sales_paused is True
