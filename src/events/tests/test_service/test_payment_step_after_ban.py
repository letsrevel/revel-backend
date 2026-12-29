"""What a banned buyer gets at each later payment step, and what staff see."""

import dataclasses
import typing as t

import pytest
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    Ticket,
    TicketTier,
)
from events.tests.payment_step_helpers import (
    FakeStripe,
    Response,
    ban,
    client_for,
    fake_stripe,
    guest_reserve,
    guest_session_step,
    make_event,
    make_person,
    make_series_pass,
    make_stripe_ready,
    make_tier,
    pass_session_step,
    pay,
    post_json,
    reserve,
    reserve_pass,
    resume,
    session_step,
)
from notifications.models import Notification

pytestmark = pytest.mark.django_db

_ALERT = "staff_banned_buyer_paid"


@pytest.fixture(autouse=True)
def stripe_api() -> t.Iterator[FakeStripe]:
    with fake_stripe() as fake:
        yield fake


@pytest.fixture
def org(organization: Organization) -> Organization:
    make_stripe_ready(organization)
    return organization


@pytest.fixture
def event(org: Organization) -> Event:
    return make_event(org)


@pytest.fixture
def tier(event: Event) -> TicketTier:
    return make_tier(event)


@dataclasses.dataclass
class Purchase:
    """A reservation that waits for its payment link."""

    buyer: RevelUser
    reservation_id: str
    session_step: t.Callable[[], Response]
    total_minor_units: int

    def open_session(self) -> str:
        response = self.session_step()
        assert response.status_code == 200, response.content
        payments = Payment.objects.filter(reservation_id=self.reservation_id)
        return payments.values_list("stripe_session_id", flat=True)[0]


def _account_purchase(tier: TicketTier, name: str = "cleo") -> Purchase:
    buyer = make_person(name)
    response = reserve(buyer, tier)
    assert response.status_code == 200, response.content
    reservation_id = response.json()["reservation_id"]
    return Purchase(buyer, reservation_id, lambda: session_step(buyer, reservation_id), 1000)


def _guest_purchase(tier: TicketTier) -> Purchase:
    response = guest_reserve("gwen@example.com", tier)
    assert response.status_code == 200, response.content
    reservation_id = response.json()["reservation_id"]
    buyer = RevelUser.objects.get(email="gwen@example.com")
    return Purchase(buyer, reservation_id, lambda: guest_session_step(reservation_id), 1000)


def _pass_purchase(series: EventSeries) -> Purchase:
    series_pass, _ = make_series_pass(series)
    buyer = make_person("dora")
    response = reserve_pass(buyer, series_pass)
    assert response.status_code == 200, response.content
    reservation_id = response.json()["reservation_id"]
    return Purchase(buyer, reservation_id, lambda: pass_session_step(buyer, reservation_id), 3000)


def _purchase(kind: str, org: Organization, series: EventSeries) -> Purchase:
    if kind == "series-pass":
        return _pass_purchase(series)
    tier = make_tier(make_event(org))
    return _guest_purchase(tier) if kind == "guest" else _account_purchase(tier)


def _ban(org: Organization, user: RevelUser) -> None:
    response = ban(org, user.email)
    assert response.status_code == 201, response.content


@pytest.mark.parametrize("kind", ["guest", "series-pass"])
def test_banned_buyer_gets_no_payment_link_at_the_session_step(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, kind: str
) -> None:
    purchase = _purchase(kind, org, event_series)
    _ban(org, purchase.buyer)

    response = purchase.session_step()

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()
    stripe_api.create.assert_not_called()


def test_ban_leaves_the_sessions_of_other_buyers_and_organizations_open(
    stripe_api: FakeStripe, org: Organization, tier: TicketTier
) -> None:
    banned = _account_purchase(tier)
    session_id = banned.open_session()
    _account_purchase(tier, "hugo").open_session()
    other_org = Organization.objects.create(name="Other", slug="other", owner=make_person("ines"))
    make_stripe_ready(other_org, "acct_other")
    elsewhere = reserve(banned.buyer, make_tier(make_event(other_org)))
    assert elsewhere.status_code == 200, elsewhere.content
    assert session_step(banned.buyer, elsewhere.json()["reservation_id"]).status_code == 200

    _ban(org, banned.buyer)

    assert stripe_api.expired_session_ids() == [session_id]


@pytest.mark.parametrize("kind", ["account", "guest", "series-pass"])
def test_payment_from_a_buyer_who_is_not_banned_sends_no_alert(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, kind: str
) -> None:
    purchase = _purchase(kind, org, event_series)
    session_id = purchase.open_session()
    _ban(org, make_person("jana"))

    assert pay(session_id, purchase.total_minor_units).status_code == 200

    assert {ticket.status for ticket in Ticket.objects.filter(user=purchase.buyer)} == {Ticket.TicketStatus.ACTIVE}
    assert not Notification.objects.filter(notification_type=_ALERT).exists()


def test_banned_buyer_cannot_resume_an_open_session(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries
) -> None:
    purchase = _purchase("series-pass", org, event_series)
    purchase.open_session()
    payment = Payment.objects.filter(reservation_id=purchase.reservation_id)[0]
    assert resume(purchase.buyer, payment.pk).status_code == 200
    _ban(org, purchase.buyer)

    response = resume(purchase.buyer, payment.pk)

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()


@pytest.mark.parametrize("kind", ["account", "guest", "series-pass"])
def test_payment_from_a_banned_buyer_is_honoured_and_staff_are_alerted_once(
    stripe_api: FakeStripe, org: Organization, event_series: EventSeries, kind: str
) -> None:
    purchase = _purchase(kind, org, event_series)
    session_id = purchase.open_session()
    _ban(org, purchase.buyer)

    assert pay(session_id, purchase.total_minor_units).status_code == 200

    tickets = list(Ticket.objects.filter(user=purchase.buyer))
    assert len(tickets) == (3 if kind == "series-pass" else 1)
    assert {ticket.status for ticket in tickets} == {Ticket.TicketStatus.ACTIVE}
    payments = Payment.objects.filter(user=purchase.buyer)
    assert {p.status for p in payments} == {Payment.PaymentStatus.SUCCEEDED}
    if kind == "series-pass":
        assert HeldSeriesPass.objects.get(user=purchase.buyer).status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    stripe_api.refund.assert_not_called()
    alerts = Notification.objects.filter(user=org.owner, notification_type=_ALERT)
    assert alerts.count() == 1

    assert pay(session_id, purchase.total_minor_units).status_code == 200

    assert alerts.count() == 1


@pytest.mark.parametrize("banned", [True, False], ids=["banned", "not-banned"])
def test_offline_pass_confirmation_tells_staff_whether_the_holder_is_banned(
    org: Organization, event_series: EventSeries, banned: bool
) -> None:
    series_pass, _ = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    buyer = make_person("fay")
    assert reserve_pass(buyer, series_pass).status_code == 200
    held_pass = HeldSeriesPass.objects.get(user=buyer)
    assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.PENDING
    if banned:
        _ban(org, buyer)

    response = post_json(
        client_for(org.owner), "confirm_series_pass_payment", series_id=event_series.pk, held_pass_id=held_pass.pk
    )

    assert response.status_code == 200, response.content
    held_pass.refresh_from_db()
    assert held_pass.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
    assert {ticket.status for ticket in Ticket.objects.filter(user=buyer)} == {Ticket.TicketStatus.ACTIVE}
    assert response.json().get("holder_banned") is banned


def test_attendee_views_do_not_say_whether_the_holder_is_banned(
    org: Organization, event: Event, event_series: EventSeries
) -> None:
    buyer = make_person("gil")
    assert reserve(buyer, make_tier(event, TicketTier.PaymentMethod.OFFLINE)).status_code == 200
    series_pass, _ = make_series_pass(event_series, TicketTier.PaymentMethod.OFFLINE)
    assert reserve_pass(buyer, series_pass).status_code == 200
    _ban(org, buyer)
    client = client_for(buyer)

    tickets = client.get(reverse("api:dashboard_tickets"))
    passes = client.get(reverse("api:list_my_series_passes"))

    assert tickets.status_code == 200, tickets.content
    assert passes.status_code == 200, passes.content
    assert tickets.json()["count"] == 4
    assert passes.json()["count"] == 1
    assert "holder_banned" not in tickets.content.decode()
    assert "holder_banned" not in passes.content.decode()
