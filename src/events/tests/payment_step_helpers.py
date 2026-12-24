"""HTTP steps of a paid checkout, shared by the reservation release and payment step tests.

Stripe is always faked (see :func:`fake_stripe`). A step that queues ``on_commit`` work takes
``run_on_commit``: run it as a committed request does, or hold it back and hand the callbacks to the caller.
"""

import contextlib
import dataclasses
import itertools
import json
import typing as t
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import stripe
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization, SeriesPass, SeriesPassTierLink, TicketTier
from events.tests.cart_helpers import to_cart

Response = t.Any
Callbacks = list[t.Callable[[], t.Any]]

_sequence = itertools.count(1)


@dataclasses.dataclass
class FakeStripe:
    """The mocks that stand in for the Stripe calls of checkout and refunds."""

    create: MagicMock
    retrieve: MagicMock
    expire: MagicMock
    refund: MagicMock

    def expired_session_ids(self) -> list[str]:
        """The session ids that ``Session.expire`` got."""
        return [c.args[0] for c in self.expire.call_args_list]

    def charged_minor_units(self) -> int:
        """The total of the line items of the last ``Session.create`` call."""
        items = self.create.call_args.kwargs["line_items"]
        return sum(item["price_data"]["unit_amount"] * item["quantity"] for item in items)


def _new_session(**kwargs: t.Any) -> SimpleNamespace:
    session_id = f"cs_test_{next(_sequence)}"
    return SimpleNamespace(id=session_id, url=f"https://checkout.example.com/{session_id}")


def _existing_session(session_id: str, **kwargs: t.Any) -> SimpleNamespace:
    return SimpleNamespace(id=session_id, url=f"https://checkout.example.com/{session_id}")


@contextlib.contextmanager
def fake_stripe() -> t.Iterator[FakeStripe]:
    """Replace the Stripe calls of these flows and the outbound webhook request: nothing reaches the network."""
    delivered = SimpleNamespace(status_code=200, headers=httpx.Headers(), body=b'{"status": 1}')
    with (
        patch("webhooks.service.delivery.safe_request", return_value=delivered),
        patch("stripe.checkout.Session.create", side_effect=_new_session) as create,
        patch("stripe.checkout.Session.retrieve", side_effect=_existing_session) as retrieve,
        patch("stripe.checkout.Session.expire") as expire,
        patch("stripe.Refund.create") as refund,
    ):
        refund.return_value.id = "re_test"
        yield FakeStripe(create=create, retrieve=retrieve, expire=expire, refund=refund)


def client_for(user: RevelUser) -> Client:
    """A client authenticated as ``user``."""
    token = RefreshToken.for_user(user).access_token  # type: ignore[attr-defined]
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


def make_person(name: str) -> RevelUser:
    """An invented person with a verified email address."""
    email = f"{name}@example.com"
    return RevelUser.objects.create_user(
        username=email,
        email=email,
        password="pass",
        first_name=name.title(),
        last_name=f"{name.title()}son",
        email_verified=True,
    )


def make_stripe_ready(organization: Organization) -> None:
    """Make the organization public and able to take online payments."""
    Organization.objects.filter(pk=organization.pk).update(
        visibility=Organization.Visibility.PUBLIC,
        stripe_account_id="acct_test",
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
    )
    organization.refresh_from_db()


def make_event(organization: Organization, **fields: t.Any) -> Event:
    """An open, public, ticketed event next week, with no tier."""
    number = next(_sequence)
    start = timezone.now() + timedelta(days=7)
    values: dict[str, t.Any] = {
        "organization": organization,
        "name": f"Gathering {number}",
        "slug": f"gathering-{number}",
        "visibility": Event.Visibility.PUBLIC,
        "event_type": Event.EventType.PUBLIC,
        "status": Event.EventStatus.OPEN,
        "start": start,
        "end": start + timedelta(hours=3),
        "requires_ticket": True,
        "max_attendees": 0,
        "can_attend_without_login": True,
        "require_ticket_names": False,
        **fields,
    }
    event = Event.objects.create(**values)
    event.ticket_tiers.all().delete()
    return event


def make_tier(event: Event, payment_method: str = TicketTier.PaymentMethod.ONLINE, **fields: t.Any) -> TicketTier:
    """A tier of 10 EUR with the given payment method."""
    values: dict[str, t.Any] = {
        "event": event,
        "name": "General",
        "price": Decimal("10.00"),
        "currency": "EUR",
        "payment_method": payment_method,
        "total_quantity": 20,
        **fields,
    }
    return TicketTier.objects.create(**values)


def make_series_pass(
    series: EventSeries, payment_method: str = TicketTier.PaymentMethod.ONLINE, events: int = 3
) -> tuple[SeriesPass, list[Event]]:
    """A pass of 10 EUR per covered event."""
    series_pass = SeriesPass.objects.create(
        event_series=series,
        name="Season",
        price=Decimal("10.00") * events,
        pro_rata_discount=Decimal("0.00"),
        currency="EUR",
        payment_method=payment_method,
        total_quantity=10,
    )
    covered = []
    for _ in range(events):
        event = make_event(series.organization, event_series=series, max_attendees=100)
        SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=make_tier(event, payment_method))
        covered.append(event)
    return series_pass, covered


def post_json(client: Client, url_name: str, data: t.Any = None, **kwargs: t.Any) -> Response:
    """POST a JSON body to ``api:<url_name>``."""
    body = "" if data is None else json.dumps(data)
    return client.post(reverse(f"api:{url_name}", kwargs=kwargs), data=body, content_type="application/json")


def reserve(buyer: RevelUser, tier: TicketTier, **extra: t.Any) -> Response:
    """Buy one ticket of ``tier`` as a logged-in user."""
    payload = to_cart(tier, {"tickets": [{"guest_name": buyer.first_name}], **extra})
    return post_json(client_for(buyer), "multi_tier_checkout", payload, event_id=tier.event_id)


def guest_reserve(email: str, tier: TicketTier) -> Response:
    """Buy one ticket of ``tier`` without an account."""
    payload = to_cart(
        tier,
        {"email": email, "first_name": "Gwen", "last_name": "Guestwright", "tickets": [{"guest_name": "Gwen"}]},
    )
    return post_json(Client(), "guest_multi_tier_checkout", payload, event_id=tier.event_id)


def reserve_pass(buyer: RevelUser, series_pass: SeriesPass) -> Response:
    """Buy a series pass as a logged-in user."""
    return post_json(client_for(buyer), "checkout_series_pass", pass_id=series_pass.pk)


def session_step(buyer: RevelUser, reservation_id: str) -> Response:
    """Ask for the payment link of a ticket reservation."""
    return post_json(client_for(buyer), "checkout_session", reservation_id=reservation_id)


def guest_session_step(reservation_id: str) -> Response:
    """Ask for the payment link of a guest reservation."""
    return post_json(Client(), "guest_checkout_session", reservation_id=reservation_id)


def pass_session_step(buyer: RevelUser, reservation_id: str) -> Response:
    """Ask for the payment link of a series-pass reservation."""
    return post_json(client_for(buyer), "series_pass_checkout_session", reservation_id=reservation_id)


def resume(buyer: RevelUser, payment_id: t.Any) -> Response:
    """Ask to resume a pending payment."""
    return client_for(buyer).get(reverse("api:resume_checkout", kwargs={"payment_id": payment_id}))


def pay(
    session_id: str, amount_minor_units: int, *, event_id: str | None = None, run_on_commit: bool = True
) -> Response:
    """Deliver ``checkout.session.completed`` to the webhook; only the signature check is faked.

    A second call with the same ``event_id`` is a redelivery.
    """
    event = stripe.Event.construct_from(
        {
            "id": event_id or f"evt_{session_id}",
            "type": "checkout.session.completed",
            "account": "acct_test",
            "data": {
                "object": {
                    "id": session_id,
                    "mode": "payment",
                    "payment_status": "paid",
                    "payment_intent": f"pi_{session_id}",
                    "amount_total": amount_minor_units,
                    "currency": "eur",
                    "metadata": {},
                }
            },
        },
        "sk_test",
    )
    with patch("events.controllers.stripe_webhook.stripe_webhooks.verify_webhook", return_value=event):
        with TestCase.captureOnCommitCallbacks(execute=run_on_commit):
            return Client().post(
                reverse("api:handle_webhook"),
                data="{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="test",
            )


def ban(organization: Organization, email: str, *, run_on_commit: bool = True) -> Response:
    """Add ``email`` to the organization blacklist, as the owner."""
    with TestCase.captureOnCommitCallbacks(execute=run_on_commit):
        return post_json(
            client_for(organization.owner),
            "create_blacklist_entry",
            {"email": email, "reason": "House rules"},
            slug=organization.slug,
        )


def set_member_status(organization: Organization, user: RevelUser, status: str) -> Response:
    """Change a member's status through the staff member endpoint."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client_for(organization.owner).put(
            reverse("api:update_organization_member", kwargs={"slug": organization.slug, "user_id": user.pk}),
            data={"status": status},
            content_type="application/json",
        )


def cancel_event(
    event: Event, *, refund_tickets: bool = False, run_on_commit: bool = True
) -> tuple[Response, Callbacks]:
    """Cancel an event through the status endpoint; return the response and the queued callbacks."""
    with TestCase.captureOnCommitCallbacks(execute=run_on_commit) as callbacks:
        response = post_json(
            client_for(event.organization.owner),
            "update_event_status",
            {"refund_tickets": refund_tickets},
            event_id=event.pk,
            status=Event.EventStatus.CANCELLED.value,
        )
    return response, callbacks


def run_held_back(callbacks: Callbacks) -> None:
    """Run callbacks that were held back, and what they queue in turn."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        for callback in callbacks:
            callback()
