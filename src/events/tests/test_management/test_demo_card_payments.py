"""Tests for the move of the Stripe test account to the venue persona (``reset_events``, #1989)."""

import datetime as dt
import typing as t
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
import stripe._api_requestor
from django.core.management import call_command
from django.db.models import Sum
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.management.commands.demo_persona_helpers import PERSONAS
from events.management.commands.demo_persona_helpers.card_payments import (
    ALPHA_SLUG,
    move_test_stripe_account,
)
from events.management.commands.demo_persona_helpers.stages import VENUE_SLUG
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    Payment,
    PlatformFeeInvoice,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.service import revenue_aggregation
from events.service.invoice_service import generate_invoices_for_period
from events.service.ticket_service import check_online_payment_prerequisites
from events.tasks import reset_demo_data

pytestmark = pytest.mark.django_db

ACCOUNT = "acct_demo_test_1989"
ONLINE = TicketTier.PaymentMethod.ONLINE
OFFLINE = TicketTier.PaymentMethod.OFFLINE


@pytest.fixture(autouse=True)
def demo_mode(settings: t.Any, tmp_path: t.Any) -> None:
    settings.DEMO_MODE = True
    settings.MEDIA_ROOT = tmp_path
    settings.CONNECTED_TEST_STRIPE_ID = ACCOUNT


@pytest.fixture
def no_stripe() -> t.Iterator[MagicMock]:
    """Fail on any Stripe API request and let the test assert there was none."""
    with patch.object(stripe._api_requestor._APIRequestor, "request_raw", side_effect=AssertionError) as request:
        yield request


@pytest.fixture
def alpha(django_user_model: type[RevelUser]) -> Organization:
    """Org Alpha as ``bootstrap_events`` leaves it: connected, with an ONLINE tier."""
    owner = django_user_model.objects.create_user(username="alpha@example.com", email="alpha@example.com")
    organization = Organization.objects.create(
        name="Revel Events Collective",
        slug=ALPHA_SLUG,
        owner=owner,
        stripe_account_id=ACCOUNT,
        stripe_charges_enabled=True,
        stripe_details_submitted=True,
    )
    event = Event.objects.create(
        organization=organization, name="Alpha night", slug="alpha-night", start=timezone.now() + dt.timedelta(days=7)
    )
    TicketTier.objects.create(event=event, name="Card", price=Decimal("20"), payment_method=ONLINE)
    series = EventSeries.objects.create(organization=organization, name="Alpha series", slug="alpha-series")
    SeriesPass.objects.create(
        event_series=series, name="Alpha pass", price=Decimal("30"), pro_rata_discount=Decimal("0")
    )
    tier = MembershipTier.objects.create(organization=organization, name="Alpha members")
    MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Alpha monthly",
        price=Decimal("10"),
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    return organization


@pytest.fixture
def bystander(alpha: Organization) -> TicketTier:
    """An ONLINE tier of a third organization."""
    organization = Organization.objects.create(name="Bystander", slug="bystander", owner=alpha.owner)
    event = Event.objects.create(
        organization=organization, name="Other night", slug="other-night", start=timezone.now() + dt.timedelta(days=7)
    )
    return TicketTier.objects.create(event=event, name="Card", price=Decimal("20"), payment_method=ONLINE)


@pytest.fixture
def venue() -> Organization:
    next(persona for persona in PERSONAS if persona.key == "venue").seed()
    return Organization.objects.get(slug=VENUE_SLUG)


def _venue_tiers(venue: Organization) -> list[tuple[str, str, Decimal]]:
    rows = TicketTier.objects.filter(event__organization=venue).order_by("event__slug", "name")
    return list(rows.values_list("name", "payment_method", "price"))


def _owner_client(organization: Organization) -> Client:
    token = RefreshToken.for_user(organization.owner).access_token  # type: ignore[attr-defined]
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


def test_moves_the_account_and_the_payment_methods(
    alpha: Organization,
    venue: Organization,
    bystander: TicketTier,
    no_stripe: MagicMock,
    django_capture_on_commit_callbacks: t.Any,
    mailoutbox: list[t.Any],
) -> None:
    venue_plans = MembershipSubscriptionPlan.objects.filter(tier__organization=venue)
    plans_before = list(venue_plans.values_list("payment_method", flat=True))

    with django_capture_on_commit_callbacks(execute=True):
        move_test_stripe_account()

    alpha.refresh_from_db()
    venue.refresh_from_db()
    assert alpha.stripe_account_id is None
    assert not alpha.stripe_charges_enabled
    assert not alpha.stripe_details_submitted
    assert SeriesPass.objects.get(event_series__organization=alpha).payment_method == OFFLINE
    alpha_plan = MembershipSubscriptionPlan.objects.get(tier__organization=alpha)
    assert alpha_plan.payment_method == MembershipSubscriptionPlan.PaymentMethod.OFFLINE
    bystander.refresh_from_db()
    assert bystander.payment_method == ONLINE
    alpha_tier = TicketTier.objects.get(event__organization=alpha, name="Card")
    assert alpha_tier.payment_method == OFFLINE
    assert alpha_tier.manual_payment_instructions

    assert venue.stripe_account_id == ACCOUNT
    check_online_payment_prerequisites(venue)  # raises if a new tier or checkout would be refused
    assert venue.vat_id == ""
    assert venue.vat_rate == Decimal("20")
    assert venue.invoicing_mode == Organization.InvoicingMode.NONE
    methods = {(method, price > 0) for _, method, price in _venue_tiers(venue)}
    assert methods == {(ONLINE, True), (TicketTier.PaymentMethod.FREE, False)}
    assert SeriesPass.objects.get(event_series__organization=venue).payment_method == ONLINE
    assert plans_before and list(venue_plans.values_list("payment_method", flat=True)) == plans_before
    no_stripe.assert_not_called()
    assert not mailoutbox


def test_records_one_card_sale_per_seeded_ticket(alpha: Organization, venue: Organization) -> None:
    move_test_stripe_account()

    sold = Ticket.objects.filter(event__organization=venue, tier__payment_method=ONLINE)
    payments = Payment.objects.filter(ticket__event__organization=venue)
    assert sold.exists()
    assert payments.count() == sold.count()
    for payment in payments.select_related("ticket__tier"):
        ticket = payment.ticket
        assert payment.status == Payment.PaymentStatus.SUCCEEDED
        assert payment.amount == (ticket.price_paid if ticket.price_paid is not None else ticket.tier.price)
        assert payment.platform_fee == 0
        assert payment.stripe_payment_intent_id is None
        assert payment.stripe_session_id.startswith("demo_seed_")
    for held in HeldSeriesPass.objects.filter(series_pass__event_series__organization=venue):
        of_pass = payments.filter(ticket__held_pass=held)
        assert of_pass.aggregate(total=Sum("amount"))["total"] == held.price_paid
        assert set(of_pass.values_list("stripe_session_id", flat=True)) == {held.stripe_session_id}

    today = timezone.localdate()
    scope = revenue_aggregation.ReportScope(
        org=venue, event_id=None, date_from=today - dt.timedelta(days=1), date_to=today + dt.timedelta(days=1)
    )
    report = revenue_aggregation.build_revenue_report_data(scope)
    gross = sum(bucket.gross for section in report.sections for bucket in section.rate_buckets)
    assert gross == payments.aggregate(total=Sum("amount"))["total"]


def test_seeded_sales_make_no_invoice(alpha: Organization, venue: Organization) -> None:
    move_test_stripe_account()

    today = timezone.localdate()
    generate_invoices_for_period(today.replace(day=1), today)

    assert not PlatformFeeInvoice.objects.filter(organization=venue).exists()
    # No buyer billing snapshot: no attendee invoice, also if the organizer turns invoicing on later.
    assert not Payment.objects.filter(ticket__event__organization=venue, buyer_billing_snapshot__isnull=False).exists()


def test_the_owner_can_cancel_a_seeded_card_ticket(
    alpha: Organization, venue: Organization, no_stripe: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    move_test_stripe_account()
    ticket = Ticket.objects.filter(
        event__organization=venue,
        event__start__gt=timezone.now(),
        tier__payment_method=ONLINE,
        held_pass__isnull=True,
    ).first()
    assert ticket is not None

    with django_capture_on_commit_callbacks(execute=True):
        response = _owner_client(venue).post(
            reverse("api:cancel_ticket", kwargs={"event_id": ticket.event_id, "ticket_id": ticket.pk}),
            data={},
            content_type="application/json",
        )

    assert response.status_code == 200, response.content
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CANCELLED
    no_stripe.assert_not_called()


def test_a_refund_of_a_seeded_card_ticket_is_refused(
    alpha: Organization, venue: Organization, no_stripe: MagicMock
) -> None:
    """A known demo limit: the seeded sale has no PaymentIntent, so there is no charge to refund."""
    move_test_stripe_account()
    ticket = Ticket.objects.filter(
        event__organization=venue,
        event__start__gt=timezone.now(),
        tier__payment_method=ONLINE,
        held_pass__isnull=True,
    ).first()
    assert ticket is not None

    response = _owner_client(venue).post(
        reverse("api:cancel_ticket", kwargs={"event_id": ticket.event_id, "ticket_id": ticket.pk}),
        data={"refund_amount": "1.00"},
        content_type="application/json",
    )

    assert response.status_code == 409, response.content
    ticket.refresh_from_db()
    assert ticket.status != Ticket.TicketStatus.CANCELLED
    no_stripe.assert_not_called()


def test_the_owner_can_cancel_an_event_with_refunds(
    alpha: Organization, venue: Organization, no_stripe: MagicMock, django_capture_on_commit_callbacks: t.Any
) -> None:
    """A night with single tickets and pass tickets, all with a seeded ``Payment``."""
    move_test_stripe_account()
    night = Event.objects.get(organization=venue, slug="nachtschicht")
    assert Ticket.objects.filter(event=night, held_pass__isnull=False).exists()

    with django_capture_on_commit_callbacks(execute=True):
        response = _owner_client(venue).post(
            reverse("api:update_event_status", kwargs={"event_id": night.pk, "status": Event.EventStatus.CANCELLED}),
            data={"refund_tickets": True},
            content_type="application/json",
        )

    assert response.status_code == 200, response.content
    assert not Ticket.objects.filter(event=night).exclude(status=Ticket.TicketStatus.CANCELLED).exists()
    no_stripe.assert_not_called()


def test_the_scheduled_demo_reset_asks_for_card_payments() -> None:
    with patch("events.tasks.organization.call_command") as command:
        reset_demo_data()

    command.assert_called_once_with("reset_events", "--no-input", "--venue-card-payments")


def test_without_an_account_id_nothing_changes(settings: t.Any, alpha: Organization, venue: Organization) -> None:
    settings.CONNECTED_TEST_STRIPE_ID = None
    before = _venue_tiers(venue)

    move_test_stripe_account()

    alpha.refresh_from_db()
    venue.refresh_from_db()
    assert alpha.stripe_account_id == ACCOUNT
    assert alpha.is_stripe_connected
    assert venue.stripe_account_id is None
    assert venue.billing_name == ""
    assert _venue_tiers(venue) == before
    assert not Payment.objects.exists()


def test_reset_events_moves_the_account_only_with_the_flag(
    monkeypatch: pytest.MonkeyPatch, no_stripe: MagicMock
) -> None:
    """Real seeds and resets. Bootstrap and a plain reset leave Alpha connected; two resets with the flag agree."""
    monkeypatch.setenv("CONNECTED_TEST_STRIPE_ID", ACCOUNT)  # bootstrap_events reads the environment

    def state() -> tuple[t.Any, ...]:
        organizations = Organization.objects.order_by("slug")
        return (
            list(organizations.values_list("slug", "stripe_account_id", "stripe_charges_enabled")),
            sorted(TicketTier.objects.values_list("event__slug", "name", "payment_method")),
            Payment.objects.count(),
        )

    call_command("bootstrap_events")
    call_command("bootstrap_demo_personas", stdout=StringIO())
    assert Organization.objects.get(slug=ALPHA_SLUG).stripe_account_id == ACCOUNT

    call_command("reset_events", "--no-input", stdout=StringIO())
    assert Organization.objects.get(stripe_account_id=ACCOUNT).slug == ALPHA_SLUG

    call_command("reset_events", "--no-input", "--venue-card-payments", stdout=StringIO())
    first = state()
    call_command("reset_events", "--no-input", "--venue-card-payments", stdout=StringIO())

    assert state() == first
    assert Organization.objects.get(stripe_account_id=ACCOUNT).slug == VENUE_SLUG
    assert not TicketTier.objects.filter(event__organization__slug=ALPHA_SLUG, payment_method=ONLINE).exists()
