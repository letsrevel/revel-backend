"""Fixtures for the account erasure tests (#1476): a holder with personal data and events at the 120-day edge."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from accounts.service.account_tokens import create_deletion_token
from conftest import RevelUserFactory
from events.models import Event, EventSeries, Organization, Payment, Ticket, TicketTier

HOLDER_EMAIL = "holder@example.com"


@pytest.fixture
def holder(revel_user_factory: RevelUserFactory) -> RevelUser:
    """An account with every personal field set."""
    return revel_user_factory.create_user(
        username=HOLDER_EMAIL,
        email=HOLDER_EMAIL,
        first_name="Ada",
        last_name="Lovelace",
        preferred_name="Ada L",
        pronouns="she/her",
        phone_number="+436601234567",
        bio="Hello",
        email_verified=True,
    )


@pytest.fixture
def ended_event_factory(organization: Organization, event_series: EventSeries) -> t.Callable[[timedelta], Event]:
    """An event of the series that ended ``ago`` before now (a negative ``ago`` is in the future)."""

    def _make(ago: timedelta) -> Event:
        end = timezone.now() - ago
        created = Event.objects.create(
            organization=organization,
            event_series=event_series,
            name=f"Event {ago}",
            start=end - timedelta(hours=2),
            end=end,
            status="open",
            requires_ticket=True,
        )
        created.ticket_tiers.update(sales_paused=False)  # the default tier starts paused (#1766)
        return created

    return _make


def make_ticket(user: RevelUser, event: Event, status: str = Ticket.TicketStatus.ACTIVE, **kwargs: t.Any) -> Ticket:
    """A ticket of ``user`` on a fresh online tier of ``event``."""
    tier = TicketTier.objects.create(
        event=event,
        name=f"Tier {TicketTier.objects.count()}",
        price=10,
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    return Ticket.objects.create(event=event, tier=tier, user=user, status=status, **kwargs)


def make_payment(ticket: Ticket, status: str = Payment.PaymentStatus.SUCCEEDED) -> Payment:
    """A Stripe payment of ``ticket`` by its holder."""
    return Payment.objects.create(
        ticket=ticket,
        user=ticket.user,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        status=status,
        stripe_session_id=f"cs_{ticket.pk}",
        stripe_payment_intent_id=f"pi_{ticket.pk}",
    )


def client_for(user: RevelUser) -> Client:
    """An API client that is signed in as ``user``."""
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def delete_through_api(user: RevelUser) -> None:
    """Confirm the account deletion through the API.

    The background task and its after-commit steps run at the commit of the request (eager Celery). So the test
    needs ``@pytest.mark.django_db(transaction=True)``, or ``captureOnCommitCallbacks(execute=True)`` around the call.
    """
    response = Client().post(
        reverse("api:delete-account-confirm"),
        data={"token": create_deletion_token(user)},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


@pytest.fixture
def media_root(settings: t.Any, tmp_path: t.Any) -> t.Any:
    """An empty media folder of its own for the test."""
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path
