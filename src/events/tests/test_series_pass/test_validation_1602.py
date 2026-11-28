"""Series pass admin rules (#1602): sales window, FREE with a price, ONLINE without Stripe.

An existing row that already breaks a rule stays editable for other fields.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.exceptions import StripeNotConnectedError
from events.models import EventSeries, Organization, SeriesPass, TicketTier
from events.schema.series_pass import SeriesPassUpdateSchema
from events.service.series_pass_admin_service import update_series_pass

pytestmark = pytest.mark.django_db


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


@pytest.fixture
def offline_series_pass(event_series: EventSeries) -> SeriesPass:
    return SeriesPass.objects.create(
        event_series=event_series,
        name="Offline Season Ticket",
        price=Decimal("50.00"),
        pro_rata_discount=Decimal("5.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.OFFLINE,
    )


def _create_payload(**overrides: t.Any) -> dict[str, t.Any]:
    payload: dict[str, t.Any] = {
        "name": "Season Ticket",
        "price": "100.00",
        "pro_rata_discount": "10.00",
        "payment_method": "offline",
        "purchasable_by": "public",
        "tier_links": [],
    }
    payload.update(overrides)
    return payload


def _post_json(client: Client, url: str, payload: t.Any) -> t.Any:
    return client.post(url, data=orjson.dumps(payload), content_type="application/json")


def _patch_json(client: Client, url: str, payload: t.Any) -> t.Any:
    return client.patch(url, data=orjson.dumps(payload), content_type="application/json")


def _series_url(name: str, series_pass: SeriesPass) -> str:
    return reverse(f"api:{name}", kwargs={"series_id": series_pass.event_series_id, "pass_id": series_pass.pk})


def _connect_stripe(organization: Organization) -> None:
    """Give the organization Stripe Connect with no platform fee, so no billing info is needed."""
    Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id="acct_1602",
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
        platform_fee_percent=Decimal("0.00"),
        platform_fee_fixed=Decimal("0.00"),
    )


def test_create_series_pass_refuses_a_sales_end_at_or_before_the_sales_start(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    url = reverse("api:create_series_pass", kwargs={"series_id": event_series.pk})
    now = timezone.now()
    for end in (now, now - timedelta(hours=1)):
        payload = _create_payload(sales_start_at=now.isoformat(), sales_end_at=end.isoformat())

        response = _post_json(organization_owner_client, url, payload)

        assert response.status_code == 400
        assert "sales_end_at" in orjson.dumps(response.json()).decode()
    assert not SeriesPass.objects.filter(event_series=event_series).exists()


def test_update_series_pass_refuses_a_window_change_that_ends_before_the_start(
    organization_owner_client: Client, offline_series_pass: SeriesPass
) -> None:
    now = timezone.now()
    SeriesPass.objects.filter(pk=offline_series_pass.pk).update(
        sales_start_at=now, sales_end_at=now + timedelta(days=1)
    )

    response = _patch_json(
        organization_owner_client,
        _series_url("update_series_pass", offline_series_pass),
        {"sales_end_at": (now - timedelta(days=1)).isoformat()},
    )

    assert response.status_code == 400
    offline_series_pass.refresh_from_db()
    assert offline_series_pass.sales_end_at == now + timedelta(days=1)


def test_a_pass_with_a_bad_stored_window_stays_editable_for_other_fields(
    organization_owner_client: Client, offline_series_pass: SeriesPass
) -> None:
    now = timezone.now()
    SeriesPass.objects.filter(pk=offline_series_pass.pk).update(
        sales_start_at=now, sales_end_at=now - timedelta(days=1)
    )

    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", offline_series_pass), {"name": "Renamed"}
    )

    assert response.status_code == 200
    offline_series_pass.refresh_from_db()
    assert offline_series_pass.name == "Renamed"


def test_create_series_pass_refuses_a_free_pass_with_a_price(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    url = reverse("api:create_series_pass", kwargs={"series_id": event_series.pk})

    response = _post_json(organization_owner_client, url, _create_payload(payment_method="free", price="10.00"))

    assert response.status_code == 400
    assert "price" in orjson.dumps(response.json()).decode()
    assert not SeriesPass.objects.filter(event_series=event_series).exists()


def test_update_series_pass_refuses_a_price_or_method_change_that_makes_it_free_with_a_price(
    organization_owner_client: Client, offline_series_pass: SeriesPass
) -> None:
    url = _series_url("update_series_pass", offline_series_pass)

    # offline pass, price 50: switching the method to FREE leaves a price.
    assert _patch_json(organization_owner_client, url, {"payment_method": "free"}).status_code == 400
    # A FREE pass at price 0: raising the price is refused.
    SeriesPass.objects.filter(pk=offline_series_pass.pk).update(
        payment_method=TicketTier.PaymentMethod.FREE, price=Decimal("0.00")
    )
    assert _patch_json(organization_owner_client, url, {"price": "5.00"}).status_code == 400

    offline_series_pass.refresh_from_db()
    assert offline_series_pass.price == Decimal("0.00")


def test_a_free_pass_with_a_stored_price_stays_editable_for_other_fields(
    organization_owner_client: Client, series_pass: SeriesPass
) -> None:
    """The ``series_pass`` fixture is a legacy FREE pass with a price."""
    assert series_pass.price > 0

    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", series_pass), {"name": "Renamed"}
    )

    assert response.status_code == 200


def test_create_online_series_pass_without_stripe_returns_400(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    url = reverse("api:create_series_pass", kwargs={"series_id": event_series.pk})

    response = _post_json(organization_owner_client, url, _create_payload(payment_method="online"))

    assert response.status_code == 400
    assert "stripe" in response.json()["detail"].lower()
    assert not SeriesPass.objects.filter(event_series=event_series).exists()


def test_create_online_series_pass_with_stripe_succeeds(
    organization_owner_client: Client, event_series: EventSeries, organization: Organization
) -> None:
    _connect_stripe(organization)
    url = reverse("api:create_series_pass", kwargs={"series_id": event_series.pk})

    response = _post_json(organization_owner_client, url, _create_payload(payment_method="online"))

    assert response.status_code == 200
    assert response.json()["payment_method"] == "online"


def test_update_series_pass_to_online_without_stripe_returns_400(
    organization_owner_client: Client, offline_series_pass: SeriesPass
) -> None:
    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", offline_series_pass), {"payment_method": "online"}
    )

    assert response.status_code == 400
    offline_series_pass.refresh_from_db()
    assert offline_series_pass.payment_method == TicketTier.PaymentMethod.OFFLINE


def test_update_series_pass_to_online_with_stripe_succeeds(
    organization_owner_client: Client, offline_series_pass: SeriesPass, organization: Organization
) -> None:
    _connect_stripe(organization)

    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", offline_series_pass), {"payment_method": "online"}
    )

    assert response.status_code == 200


def test_editing_another_field_of_an_online_pass_without_stripe_succeeds(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    """An ONLINE pass that predates the gate stays editable: the check runs only when the method is sent."""
    online = SeriesPass.objects.create(
        event_series=event_series,
        name="Legacy Online",
        pro_rata_discount=Decimal("0.00"),
        price=Decimal("20.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )

    response = _patch_json(organization_owner_client, _series_url("update_series_pass", online), {"name": "Renamed"})

    assert response.status_code == 200


def test_update_series_pass_with_a_null_payment_method_returns_400(
    organization_owner_client: Client, offline_series_pass: SeriesPass
) -> None:
    """An explicit null method is a validation error (400), not a crash in the Stripe check."""
    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", offline_series_pass), {"payment_method": None}
    )

    assert response.status_code == 400
    offline_series_pass.refresh_from_db()
    assert offline_series_pass.payment_method == TicketTier.PaymentMethod.OFFLINE


def test_editing_an_online_pass_with_its_unchanged_method_without_stripe_succeeds(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    """The edit form always sends the method; an unchanged ONLINE method must not run the Stripe check."""
    online = SeriesPass.objects.create(
        event_series=event_series,
        name="Legacy Online",
        pro_rata_discount=Decimal("0.00"),
        price=Decimal("20.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )

    response = _patch_json(
        organization_owner_client,
        _series_url("update_series_pass", online),
        {"name": "Renamed", "payment_method": "online"},
    )

    assert response.status_code == 200
    online.refresh_from_db()
    assert online.name == "Renamed"
    assert online.payment_method == TicketTier.PaymentMethod.ONLINE


def test_update_free_series_pass_with_a_null_price_returns_400(
    organization_owner_client: Client, series_pass: SeriesPass
) -> None:
    """clean() runs after clean_fields records the null error; it must not crash comparing None > 0."""
    response = _patch_json(organization_owner_client, _series_url("update_series_pass", series_pass), {"price": None})

    assert response.status_code == 400


def test_update_series_pass_to_online_with_fees_and_no_billing_info_returns_422(
    organization_owner_client: Client, offline_series_pass: SeriesPass, organization: Organization
) -> None:
    """A real change to ONLINE runs the billing-info gate too: platform fees with no billing info is a 422."""
    _connect_stripe(organization)
    Organization.objects.filter(pk=organization.pk).update(
        platform_fee_percent=Decimal("5.00"), vat_country_code="", billing_address="", billing_name=""
    )

    response = _patch_json(
        organization_owner_client, _series_url("update_series_pass", offline_series_pass), {"payment_method": "online"}
    )

    assert response.status_code == 422
    offline_series_pass.refresh_from_db()
    assert offline_series_pass.payment_method == TicketTier.PaymentMethod.OFFLINE


def test_update_series_pass_compares_the_method_with_the_locked_row_not_a_stale_instance(
    event_series: EventSeries,
) -> None:
    """A stale ONLINE instance must not skip the Stripe check when the stored pass is OFFLINE now (#1643 review)."""
    created = SeriesPass.objects.create(
        event_series=event_series,
        name="Stale Online",
        price=Decimal("20.00"),
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    stale = SeriesPass.objects.get(pk=created.pk)
    # Another request changes the pass to OFFLINE after this instance was loaded.
    SeriesPass.objects.filter(pk=created.pk).update(payment_method=TicketTier.PaymentMethod.OFFLINE)

    with pytest.raises(StripeNotConnectedError):
        update_series_pass(stale, SeriesPassUpdateSchema.model_validate({"payment_method": "online"}))

    created.refresh_from_db()
    assert created.payment_method == TicketTier.PaymentMethod.OFFLINE
