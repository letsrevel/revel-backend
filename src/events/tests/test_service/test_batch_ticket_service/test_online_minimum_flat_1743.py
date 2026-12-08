"""A paid ONLINE flat price below the online minimum is charged as the minimum (#1743).

The floor lives in ``resolve_seat_price``, the one price authority. Checkout, the VAT preview and the discount
quote all read it. 0 stays free, and non-ONLINE tiers keep their price.
"""

import types
import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import DiscountCode, Event, Organization, Payment, TicketTier
from events.schema import BuyerBillingInfoSchema, VATPreviewItemSchema
from events.service import discount_code_service
from events.service.attendee_vat_service import calculate_vat_preview
from events.service.seating.pricing import build_batch_pricing, cart_is_certainly_free, resolve_seat_price

pytestmark = pytest.mark.django_db

ONLINE = TicketTier.PaymentMethod.ONLINE


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.stripe_account_id = "acct_1743"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.platform_fee_percent = Decimal("0.00")
    organization.platform_fee_fixed = Decimal("0.00")
    organization.vat_country_code = "AT"
    organization.vat_rate = Decimal("22.00")
    organization.save()
    return organization


@pytest.fixture
def ev(org: Organization) -> Event:
    return Event.objects.create(
        organization=org,
        name="Floor Event",
        slug="floor-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        start=timezone.now() + timedelta(days=7),
        status=Event.EventStatus.OPEN,
        max_attendees=100,
        requires_ticket=True,
        max_tickets_per_user=None,
    )


@pytest.fixture
def client(organization_owner_user: RevelUser) -> Client:
    c = Client()
    c.defaults["HTTP_AUTHORIZATION"] = f"Bearer {RefreshToken.for_user(organization_owner_user).access_token}"  # type: ignore[attr-defined]
    return c


def _tier(ev: Event, price: str, method: str = ONLINE, **extra: t.Any) -> TicketTier:
    return TicketTier.objects.create(
        event=ev,
        name=f"T {price} {method}",
        price=Decimal(price),
        currency="EUR",
        payment_method=method,
        total_quantity=50,
        max_tickets_per_user=5,
        **extra,
    )


def _code(org: Organization, kind: DiscountCode.DiscountType, value: str) -> DiscountCode:
    return DiscountCode.objects.create(
        code=f"C{kind}{value}".replace(".", ""),
        organization=org,
        discount_type=kind,
        discount_value=Decimal(value),
        currency="EUR",
        max_uses_per_user=10,
    )


def _checkout(client: Client, ev: Event, tier: TicketTier, **extra: t.Any) -> t.Any:
    url = reverse("api:multi_tier_checkout", kwargs={"event_id": ev.pk})
    group = {"tier_id": str(tier.pk), "tickets": [{"guest_name": "Guest"}], **extra.pop("group", {})}
    with mock.patch("stripe.checkout.Session.create"):
        return client.post(url, data={"items": [group], **extra}, content_type="application/json")


def _amounts(response: t.Any) -> list[Decimal]:
    assert response.status_code == 200, response.content
    return [p.amount for p in Payment.objects.filter(reservation_id=response.json()["reservation_id"])]


@pytest.mark.parametrize(("price", "charged"), [("0.50", "1.00"), ("1.00", "1.00"), ("12.00", "12.00")])
def test_checkout_charges_at_least_the_minimum(client: Client, ev: Event, price: str, charged: str) -> None:
    assert _amounts(_checkout(client, ev, _tier(ev, price))) == [Decimal(charged)]


def test_zero_price_is_not_floored(client: Client, ev: Event) -> None:
    """An ONLINE tier at 0 is still refused as before; the floor does not turn it into a 1.00 charge."""
    response = _checkout(client, ev, _tier(ev, "0.00"))

    assert response.status_code == 400
    assert not Payment.objects.exists()


@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.OFFLINE, TicketTier.PaymentMethod.AT_THE_DOOR])
def test_other_methods_keep_their_price(ev: Event, method: str) -> None:
    tier = _tier(ev, "0.50", method)

    assert build_batch_pricing(tier, [None]).total == Decimal("0.50")


def test_fixed_discount_never_charges_below_the_minimum(client: Client, ev: Event, org: Organization) -> None:
    tier = _tier(ev, "0.50")
    code = _code(org, DiscountCode.DiscountType.FIXED_AMOUNT, "0.30")

    assert _amounts(_checkout(client, ev, tier, discount_code=code.code)) == [Decimal("1.00")]


def test_full_discount_stays_free(client: Client, ev: Event, org: Organization) -> None:
    tier = _tier(ev, "0.50")
    code = _code(org, DiscountCode.DiscountType.PERCENTAGE, "100.00")

    response = _checkout(client, ev, tier, discount_code=code.code)

    assert response.status_code == 200, response.content
    assert response.json()["requires_payment"] is False
    assert not Payment.objects.exists()


def test_pwyc_amount_below_the_minimum_is_refused(client: Client, ev: Event) -> None:
    """``pwyc_min`` is validated >= 1, so a PWYC amount under 1.00 is a 400, never a charge."""
    tier = _tier(ev, "0.00", price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("1.00"))

    response = _checkout(client, ev, tier, group={"pwyc_amount": "0.50"})

    assert response.status_code == 400
    assert not Payment.objects.exists()


def test_quotes_match_the_checkout_charge(client: Client, ev: Event, org: Organization, member_user: RevelUser) -> None:
    """The VAT preview and the discount quote show the amount checkout charges, at 0.50."""
    tier = _tier(ev, "0.50")
    code = _code(org, DiscountCode.DiscountType.FIXED_AMOUNT, "0.30")
    billing = BuyerBillingInfoSchema(billing_name="Mario Rossi", vat_country_code="AT")  # type: ignore[call-arg]
    item = VATPreviewItemSchema(tier_id=tier.pk, count=1, seat_ids=[], price_category_id=None)

    preview = calculate_vat_preview(ev, billing, [item])
    discounted = calculate_vat_preview(ev, billing, [item], discount_code=code.code)
    quoted = discount_code_service.preview_discount_code(code.code, org, tier, member_user)

    charged = _amounts(_checkout(client, ev, tier))
    assert [li.unit_price_gross for li in preview.line_items] == charged == [Decimal("1.00")]
    assert [li.unit_price_gross for li in discounted.line_items] == [Decimal("1.00")]
    assert quoted.discounted_price == Decimal("1.00")


@pytest.mark.parametrize(
    ("category_price", "method", "expected"),
    [
        ("0.50", ONLINE, "1.00"),
        ("1.00", ONLINE, "1.00"),
        ("0", ONLINE, "0"),
        ("0.50", TicketTier.PaymentMethod.OFFLINE, "0.50"),
    ],
)
def test_category_price_is_floored_for_online_only(category_price: str, method: str, expected: str) -> None:
    """The category branch of ``resolve_seat_price`` floors like the flat branch."""
    category_id = uuid.uuid4()
    tier = TicketTier(price=Decimal("5.00"), payment_method=method)
    seat = types.SimpleNamespace(default_price_category_id=category_id)

    price = resolve_seat_price(tier, t.cast(t.Any, seat), {category_id: Decimal(category_price)})

    assert price == Decimal(expected)


@pytest.mark.parametrize(
    ("price", "method", "code_value", "expected"),
    [
        ("0.50", ONLINE, "0.50", False),  # checkout charges 1.00, so the VAT context is needed
        ("1.00", ONLINE, "1.00", True),  # a full discount stays free
        ("0.50", TicketTier.PaymentMethod.OFFLINE, "0.50", True),  # the floor is ONLINE only
    ],
)
def test_free_cart_predictor_follows_the_floor(
    ev: Event, org: Organization, price: str, method: str, code_value: str, expected: bool
) -> None:
    """``cart_is_certainly_free`` must agree with ``build_batch_pricing`` about a floored base price."""
    tier = _tier(ev, price, method)
    code = _code(org, DiscountCode.DiscountType.FIXED_AMOUNT, code_value)

    assert cart_is_certainly_free(tier, discount_code=code) is expected
    assert (build_batch_pricing(tier, [None], discount_code=code).total <= 0) is expected
