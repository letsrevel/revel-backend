"""An ONLINE series pass is never below the online minimum (#1629).

The rule runs on a new row and on a changed price or method. A stored row below the minimum stays editable for
other fields. A pro-rata quote of an ONLINE pass that falls below the minimum is raised to it (0 stays free).
"""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import EventSeries, HeldSeriesPass, Organization, SeriesPass, TicketTier
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.service.series_pass_service import get_quote
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db

_ONLINE = TicketTier.PaymentMethod.ONLINE
_OFFLINE = TicketTier.PaymentMethod.OFFLINE


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _stripe(organization: Organization) -> None:
    Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id="acct_1629",
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
        platform_fee_percent=Decimal("0.00"),
        platform_fee_fixed=Decimal("0.00"),
    )


def _pass(event_series: EventSeries, method: str, price: str = "50.00") -> SeriesPass:
    return SeriesPass.objects.create(
        event_series=event_series,
        name="Pass",
        price=Decimal(price),
        pro_rata_discount=Decimal("5.00"),
        currency="EUR",
        payment_method=method,
    )


def _json(client: Client, method: str, url: str, payload: t.Any) -> t.Any:
    return getattr(client, method)(url, data=orjson.dumps(payload), content_type="application/json")


def _pass_url(series_pass: SeriesPass) -> str:
    kwargs = {"series_id": series_pass.event_series_id, "pass_id": series_pass.pk}
    return reverse("api:update_series_pass", kwargs=kwargs)


def test_create_refuses_an_online_pass_below_the_minimum(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    url = reverse("api:create_series_pass", kwargs={"series_id": event_series.pk})
    payload = {"name": "Cheap", "price": "0.50", "pro_rata_discount": "0.00", "payment_method": "online"}

    response = _json(organization_owner_client, "post", url, payload)

    assert response.status_code == 400
    assert "price" in orjson.dumps(response.json()).decode()
    assert not SeriesPass.objects.filter(event_series=event_series).exists()


def test_update_refuses_a_price_below_the_minimum_on_an_online_pass(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    online = _pass(event_series, _ONLINE)

    response = _json(organization_owner_client, "patch", _pass_url(online), {"price": "0.50"})

    assert response.status_code == 400
    online.refresh_from_db()
    assert online.price == Decimal("50.00")


def test_update_refuses_to_switch_a_cheap_offline_pass_to_online(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    offline = _pass(event_series, _OFFLINE, price="0.50")

    response = _json(organization_owner_client, "patch", _pass_url(offline), {"payment_method": "online"})

    assert response.status_code == 400


def test_a_legacy_online_pass_below_the_minimum_stays_editable_for_other_fields(
    organization_owner_client: Client, event_series: EventSeries
) -> None:
    legacy = _pass(event_series, _ONLINE)
    SeriesPass.objects.filter(pk=legacy.pk).update(price=Decimal("0.50"))

    response = _json(organization_owner_client, "patch", _pass_url(legacy), {"name": "Renamed"})

    assert response.status_code == 200
    legacy.refresh_from_db()
    assert (legacy.name, legacy.price) == ("Renamed", Decimal("0.50"))


@pytest.fixture
def quoted_pass(event_series: EventSeries) -> SeriesPass:
    """One past and three upcoming covered events. Price 5.40, discount 5.00: the pro-rata quote is 0.40."""
    series_pass = _pass(event_series, _ONLINE)
    cover(series_pass, "past", days=-1)
    for i in range(3):
        cover(series_pass, f"up-{i}", days=i + 1)
    SeriesPass.objects.filter(pk=series_pass.pk).update(price=Decimal("5.40"), pro_rata_discount=Decimal("5.00"))
    series_pass.refresh_from_db()
    return series_pass


def test_an_online_quote_below_the_minimum_is_raised_to_it(quoted_pass: SeriesPass) -> None:
    quote = get_quote(quoted_pass)

    assert quote.price == Decimal("1")


def test_an_offline_quote_keeps_its_price(quoted_pass: SeriesPass) -> None:
    SeriesPass.objects.filter(pk=quoted_pass.pk).update(payment_method=_OFFLINE)
    quoted_pass.refresh_from_db()

    assert get_quote(quoted_pass).price == Decimal("0.40")


def test_an_online_quote_of_zero_stays_free(quoted_pass: SeriesPass) -> None:
    SeriesPass.objects.filter(pk=quoted_pass.pk).update(pro_rata_discount=Decimal("50.00"))
    quoted_pass.refresh_from_db()

    assert get_quote(quoted_pass).price == Decimal("0.00")


def test_the_checkout_charges_the_raised_price(quoted_pass: SeriesPass, revel_user: RevelUser) -> None:
    with patch("events.service.stripe_service.reserve_series_pass_payments"):
        result = SeriesPassPurchaseService(quoted_pass, revel_user).purchase()

    assert isinstance(result, tuple)
    held_pass = result[0]
    assert isinstance(held_pass, HeldSeriesPass)
    assert held_pass.price_paid == Decimal("1")
