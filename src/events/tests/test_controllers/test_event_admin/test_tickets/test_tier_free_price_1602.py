"""A FREE tier cannot have a price (#1602); a stored tier that breaks the rule stays editable for other fields."""

from decimal import Decimal

import orjson
import pytest
from django.core.exceptions import ValidationError
from django.test.client import Client
from django.urls import reverse

from events.models import Event, TicketTier

pytestmark = pytest.mark.django_db


def _free_tier_with_price(event: Event) -> TicketTier:
    """A legacy row: ``update()`` skips ``clean()``, as a row saved before the rule would be."""
    tier = TicketTier.objects.create(
        event=event, name="Legacy Free", price=Decimal("0.00"), payment_method=TicketTier.PaymentMethod.FREE
    )
    TicketTier.objects.filter(pk=tier.pk).update(price=Decimal("10.00"))
    tier.refresh_from_db()
    return tier


def test_model_refuses_a_new_free_tier_with_a_price(event: Event) -> None:
    with pytest.raises(ValidationError) as exc_info:
        TicketTier.objects.create(
            event=event, name="Bad", price=Decimal("5.00"), payment_method=TicketTier.PaymentMethod.FREE
        )

    assert "price" in exc_info.value.message_dict


def test_model_refuses_to_switch_a_priced_tier_to_free_or_to_price_a_free_tier(event: Event) -> None:
    offline = TicketTier.objects.create(
        event=event, name="Paid", price=Decimal("5.00"), payment_method=TicketTier.PaymentMethod.OFFLINE
    )
    offline.payment_method = TicketTier.PaymentMethod.FREE
    with pytest.raises(ValidationError):
        offline.save()

    free = TicketTier.objects.create(
        event=event, name="Free", price=Decimal("0.00"), payment_method=TicketTier.PaymentMethod.FREE
    )
    free.price = Decimal("1.00")
    with pytest.raises(ValidationError):
        free.save()


def test_model_saves_a_stored_free_tier_with_a_price_after_an_unrelated_edit(event: Event) -> None:
    tier = _free_tier_with_price(event)

    tier.name = "Renamed"
    tier.save()

    tier.refresh_from_db()
    assert tier.name == "Renamed"
    assert tier.price == Decimal("10.00")


def test_create_api_refuses_a_free_tier_with_a_price(organization_owner_client: Client, event: Event) -> None:
    url = reverse("api:create_ticket_tier", kwargs={"event_id": event.pk})
    payload = {"name": "Free Priced", "price": "10.00", "currency": "EUR", "payment_method": "free"}

    response = organization_owner_client.post(url, data=orjson.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    assert not TicketTier.objects.filter(event=event, name="Free Priced").exists()


def test_update_api_refuses_a_price_or_method_change_that_leaves_a_free_tier_with_a_price(
    organization_owner_client: Client, event: Event
) -> None:
    free = TicketTier.objects.create(
        event=event, name="Free", price=Decimal("0.00"), payment_method=TicketTier.PaymentMethod.FREE
    )
    paid = TicketTier.objects.create(
        event=event, name="Paid", price=Decimal("5.00"), payment_method=TicketTier.PaymentMethod.OFFLINE
    )

    def put(tier: TicketTier, body: dict[str, str]) -> int:
        url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})
        return organization_owner_client.put(url, data=orjson.dumps(body), content_type="application/json").status_code

    assert put(free, {"price": "3.00"}) == 400
    assert put(paid, {"payment_method": "free"}) == 400
    free.refresh_from_db()
    paid.refresh_from_db()
    assert free.price == Decimal("0.00")
    assert paid.payment_method == TicketTier.PaymentMethod.OFFLINE


def test_update_api_edits_another_field_of_a_stored_free_tier_with_a_price(
    organization_owner_client: Client, event: Event
) -> None:
    tier = _free_tier_with_price(event)
    url = reverse("api:update_ticket_tier", kwargs={"event_id": event.pk, "tier_id": tier.pk})

    response = organization_owner_client.put(
        url, data=orjson.dumps({"name": "Renamed"}), content_type="application/json"
    )

    assert response.status_code == 200
    tier.refresh_from_db()
    assert tier.name == "Renamed"


def test_model_full_clean_of_a_free_tier_with_a_null_price_raises_validation_error(event: Event) -> None:
    """A null price is a field error; clean() must not raise a TypeError comparing None > 0."""
    tier = TicketTier(event=event, name="Null", payment_method=TicketTier.PaymentMethod.FREE)
    tier.price = None  # type: ignore[assignment]

    with pytest.raises(ValidationError):
        tier.full_clean()
