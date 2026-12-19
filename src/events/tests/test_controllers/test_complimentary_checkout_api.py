"""Complimentary ticket through the checkout endpoints (#1961)."""

import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import DiscountCode, Event, EventInvitation, Organization, Payment, Ticket, TicketTier
from events.service.guest import get_or_create_guest_user
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod


@pytest.fixture(autouse=True)
def setup_event(organization: Organization, event: Event) -> None:
    """Connect Stripe, allow guests and lift the per-user ticket cap."""
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    event.max_tickets_per_user = None
    event.can_attend_without_login = True
    event.save(update_fields=["max_tickets_per_user", "can_attend_without_login"])


@pytest.fixture
def invitee_client(member_user: RevelUser) -> Client:
    """API client for the invited user."""
    refresh = RefreshToken.for_user(member_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


def _tier(event: Event, method: str, **extra: t.Any) -> TicketTier:
    price = Decimal("0") if method == PM.FREE else Decimal("40.00")
    return TicketTier.objects.create(
        event=event, name=f"T-{method}", payment_method=method, price=price, currency="EUR", total_quantity=10, **extra
    )


def _post(client: Client, event: Event, tier: TicketTier, n: int = 1, **payload: t.Any) -> t.Any:
    url = reverse("api:multi_tier_checkout", kwargs={"event_id": event.id})
    cart = to_cart(tier, payload, tickets=[{"guest_name": f"G{i}"} for i in range(n)])
    return client.post(url, data=cart, content_type="application/json")


@pytest.mark.parametrize("method", [PM.FREE, PM.ONLINE, PM.OFFLINE, PM.AT_THE_DOOR])
def test_waived_invitee_checkout_is_free_and_active(
    invitee_client: Client, member_user: RevelUser, event: Event, method: str
) -> None:
    """The endpoint returns a comp ticket: requires_payment False, ACTIVE, 0.00 (NULL on FREE), no Payment."""
    tier = _tier(event, method)
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    with mock.patch("stripe.checkout.Session.create") as create:
        response = _post(invitee_client, event, tier)
        create.assert_not_called()
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["requires_payment"] is False
    assert len(body["tickets"]) == 1
    ticket = Ticket.objects.get(event=event, user=member_user)
    assert ticket.status == Ticket.TicketStatus.ACTIVE
    # A FREE tier takes the normal free path (price_paid NULL); every other method records 0.00.
    assert ticket.price_paid == (None if method == PM.FREE else Decimal("0.00"))
    assert not Payment.objects.filter(ticket=ticket).exists()


def test_second_checkout_reserves(invitee_client: Client, member_user: RevelUser, event: Event) -> None:
    """After the comp is held, a second ONLINE checkout is a normal reservation."""
    tier = _tier(event, PM.ONLINE)
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    assert _post(invitee_client, event, tier).json()["requires_payment"] is False
    body = _post(invitee_client, event, tier).json()
    assert body["requires_payment"] is True
    assert body["reservation_id"]


def test_multi_ticket_cart_is_400(invitee_client: Client, member_user: RevelUser, event: Event) -> None:
    """Two tickets for a waived invitee is a 400 with the comp message."""
    tier = _tier(event, PM.OFFLINE)
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    response = _post(invitee_client, event, tier, n=2)
    assert response.status_code == 400
    assert "complimentary invitation covers one ticket" in response.json()["detail"]
    assert not Ticket.objects.filter(event=event).exists()


def test_discount_code_ignored(
    invitee_client: Client, member_user: RevelUser, event: Event, organization: Organization
) -> None:
    """A discount code sent with a comp is neither applied nor consumed."""
    tier = _tier(event, PM.ONLINE)
    code = DiscountCode.objects.create(
        code="TEN",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10.00"),
        max_uses=5,
        is_active=True,
    )
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    response = _post(invitee_client, event, tier, discount_code="TEN")
    assert response.status_code == 200, response.content
    ticket = Ticket.objects.get(event=event, user=member_user)
    assert ticket.price_paid == Decimal("0.00")
    assert ticket.discount_code is None
    code.refresh_from_db()
    assert code.times_used == 0


def test_pwyc_still_needs_amount(invitee_client: Client, member_user: RevelUser, event: Event) -> None:
    """PWYC without pwyc_amount is rejected; with it the comp is 0.00."""
    tier = _tier(event, PM.ONLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5"))
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    assert _post(invitee_client, event, tier).status_code == 400
    response = _post(invitee_client, event, tier, pwyc_amount="20")
    assert response.status_code == 200, response.content
    assert Ticket.objects.get(event=event, user=member_user).price_paid == Decimal("0.00")


def test_sold_out_is_429(invitee_client: Client, member_user: RevelUser, event: Event) -> None:
    """A sold-out tier refuses the comp."""
    tier = _tier(event, PM.OFFLINE)
    TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=10)
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=True)
    assert _post(invitee_client, event, tier).status_code == 429


def test_invitation_without_waiver_reserves(invitee_client: Client, member_user: RevelUser, event: Event) -> None:
    """An invitation without waives_purchase is the normal paid path."""
    tier = _tier(event, PM.ONLINE)
    EventInvitation.objects.create(event=event, user=member_user, waives_purchase=False)
    body = _post(invitee_client, event, tier).json()
    assert body["requires_payment"] is True
    assert body["reservation_id"]


def test_guest_online_checkout_is_not_comped(event: Event) -> None:
    """A guest with a waiving invitation on an ONLINE tier still gets a paid reservation."""
    guest = get_or_create_guest_user("guest-comp@example.com")
    EventInvitation.objects.create(event=event, user=guest, waives_purchase=True)
    tier = _tier(event, PM.ONLINE)
    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": event.id})
    payload = {
        "email": "guest-comp@example.com",
        "first_name": "G",
        "last_name": "U",
        "items": [{"tier_id": str(tier.id), "tickets": [{"guest_name": "G U"}]}],
    }
    with mock.patch("stripe.checkout.Session.create") as create:
        response = Client().post(url, data=payload, content_type="application/json")
        create.assert_not_called()
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["requires_payment"] is True
    assert body["reservation_id"]
    ticket = Ticket.objects.get(event=event, user=guest)
    assert ticket.status == Ticket.TicketStatus.PENDING


@pytest.mark.django_db(transaction=True)
def test_guest_free_checkout_confirmation_is_not_comped(event: Event) -> None:
    """A guest who confirms by email on a FREE tier gets the plain ticket (price_paid NULL), not a 0.00 comp."""
    guest = get_or_create_guest_user("guest-free@example.com")
    EventInvitation.objects.create(event=event, user=guest, waives_purchase=True)
    tier = _tier(event, PM.FREE)
    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": event.id})
    payload = {
        "email": "guest-free@example.com",
        "first_name": "G",
        "last_name": "U",
        "items": [{"tier_id": str(tier.id), "tickets": [{"guest_name": "G U"}]}],
    }
    client = Client()
    with mock.patch("events.tasks.send_guest_ticket_confirmation.delay") as send:
        response = client.post(url, data=payload, content_type="application/json")
    assert response.status_code == 200, response.content
    token = send.call_args[0][1]
    confirm = client.post(reverse("api:confirm_guest_action"), data={"token": token}, content_type="application/json")
    assert confirm.status_code == 200, confirm.content
    ticket = Ticket.objects.get(event=event, user=guest)
    assert ticket.price_paid is None
