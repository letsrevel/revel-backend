"""What happens between a reservation and its payment: bans, ended memberships, cancelled and closed events."""

import dataclasses
import typing as t

import pytest

from accounts.models import RevelUser
from api.tests.helpers.access import (
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    buy,
    guest_buy,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    HeldSeriesPass,
    OrganizationMember,
    Payment,
    Ticket,
    TicketTier,
)
from events.tests.payment_step_helpers import (
    guest_session_step,
    pass_session_step,
    pay,
    reserve_pass,
    resume,
    session_step,
)
from notifications.models import Notification

pytestmark = pytest.mark.django_db

_ALERT = "staff_banned_buyer_paid"
_GUEST = "gwen@example.com"


@pytest.fixture(autouse=True)
def online_payments(organizer: Organizer) -> None:
    """The organization takes online payments."""
    organizer.take_online_payments()


def _event(organizer: Organizer, **fields: t.Any) -> Event:
    return organizer.event(requires_ticket=True, **fields)


def _tier(organizer: Organizer, event: Event, method: str = "online", **fields: t.Any) -> TicketTier:
    return organizer.tier(event, payment_method=method, price="10", **fields)


@dataclasses.dataclass
class Purchase:
    """A reservation that waits for its payment."""

    buyer: RevelUser
    reservation_id: str
    session_step: t.Callable[[], t.Any]
    total_minor_units: int = 1000

    def open_session(self) -> str:
        """Get the payment link; return the id of the payment session."""
        assert_accepted(self.session_step())
        session_ids = Payment.objects.filter(reservation_id=self.reservation_id).values_list(
            "stripe_session_id", flat=True
        )
        return str(session_ids[0])

    @property
    def payment(self) -> Payment:
        """One payment row of the reservation."""
        return Payment.objects.filter(reservation_id=self.reservation_id)[0]


def _reserve(tier: TicketTier, buyer: RevelUser) -> Purchase:
    reservation_id = assert_accepted(buy(buyer, tier))["reservation_id"]
    return Purchase(buyer, reservation_id, lambda: session_step(buyer, reservation_id))


def _reserve_as_guest(tier: TicketTier, email: str = _GUEST) -> Purchase:
    reservation_id = assert_accepted(guest_buy(email, tier))["reservation_id"]
    buyer = RevelUser.objects.get(email=email)
    return Purchase(buyer, reservation_id, lambda: guest_session_step(reservation_id))


def _reserve_pass(organizer: Organizer, buyer: RevelUser) -> Purchase:
    series = organizer.series()
    tiers = [_tier(organizer, _event(organizer, event_series_id=str(series.pk))) for _ in range(2)]
    series_pass = organizer.series_pass(series, tiers, payment_method="online", price="20")
    reservation_id = assert_accepted(reserve_pass(buyer, series_pass))["reservation_id"]
    return Purchase(buyer, reservation_id, lambda: pass_session_step(buyer, reservation_id), 2000)


def _ban(organizer: Organizer, buyer: RevelUser, how: str) -> None:
    """Blacklist the email, or set the member (added before) to banned."""
    if how == "blacklist":
        organizer.ban(buyer.email)
    else:
        organizer.set_member(buyer, status=OrganizationMember.MembershipStatus.BANNED.value)


def _buyer(organizer: Organizer, how: str, name: str = "cleo") -> RevelUser:
    buyer = person(name)
    if how == "member":
        organizer.add_member(buyer)
    return buyer


def _bystander(organizer: Organizer) -> Purchase:
    """Another buyer with an open payment page."""
    purchase = _reserve(_tier(organizer, _event(organizer)), person("jana"))
    purchase.open_session()
    return purchase


def _assert_paid_while_banned(
    organizer: Organizer, outside: Outside, purchase: Purchase, bystander: Purchase, tickets: int
) -> None:
    """Pay after the ban, twice: active tickets, no refund, one alert for staff and no change for the bystander."""
    session_id = str(purchase.payment.stripe_session_id)

    for _delivery in range(2):
        assert pay(session_id, purchase.total_minor_units).status_code == 200

    states = list(Ticket.objects.filter(user=purchase.buyer).values_list("status", flat=True))
    assert states == [Ticket.TicketStatus.ACTIVE] * tickets
    outside.stripe.refund.assert_not_called()
    assert Notification.objects.filter(user=organizer.owner, notification_type=_ALERT).count() == 1
    assert bystander.payment.status == Payment.PaymentStatus.PENDING


@pytest.mark.parametrize("how", ["blacklist", "member"])
def test_a74_a_ban_closes_the_payment_page_and_a_payment_still_counts(
    organizer: Organizer, outside: Outside, how: str
) -> None:
    """The open payment page is closed; money that still arrives keeps the ticket and alerts staff."""
    buyer = _buyer(organizer, how)
    purchase = _reserve(_tier(organizer, _event(organizer)), buyer)
    session_id = purchase.open_session()
    bystander = _bystander(organizer)

    _ban(organizer, buyer, how)

    assert outside.stripe.expired_session_ids() == [session_id]
    _assert_paid_while_banned(organizer, outside, purchase, bystander, 1)


@pytest.mark.parametrize("how", ["blacklist", "member"])
def test_a75_a_banned_buyer_gets_no_payment_link(organizer: Organizer, outside: Outside, how: str) -> None:
    """A ban after the reservation ends the way to a payment link."""
    tier = _tier(organizer, _event(organizer))
    buyer = _buyer(organizer, how)
    purchase = _reserve(tier, buyer)
    other = _reserve(tier, person("hugo"))
    _ban(organizer, buyer, how)

    response = purchase.session_step()

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()
    outside.stripe.create.assert_not_called()
    assert_accepted(other.session_step())


@pytest.mark.parametrize("session_open", [False, True], ids=["before-payment-step", "open-session"])
@pytest.mark.parametrize("how", ["blacklist", "member"])
def test_a75_a_banned_buyer_cannot_resume(organizer: Organizer, outside: Outside, how: str, session_open: bool) -> None:
    """A ban ends the way back to an unfinished payment."""
    tier = _tier(organizer, _event(organizer))
    buyer = _buyer(organizer, how)
    purchase, other = _reserve(tier, buyer), _reserve(tier, person("hugo"))
    if session_open:
        purchase.open_session()
        other.open_session()
    assert bool(purchase.payment.stripe_session_id) is session_open
    created = outside.stripe.create.call_count
    payment_id = purchase.payment.pk

    _ban(organizer, buyer, how)
    response = resume(buyer, payment_id)

    assert response.status_code == 404, response.content
    assert "checkout_url" not in response.json()
    assert outside.stripe.create.call_count == created
    assert_accepted(resume(other.buyer, other.payment.pk))


def test_a76_a_guest_who_is_banned_while_paying_keeps_the_ticket(organizer: Organizer, outside: Outside) -> None:
    """The open payment page is closed; money that still arrives keeps the ticket and alerts staff."""
    event = _event(organizer, can_attend_without_login=True)
    purchase = _reserve_as_guest(_tier(organizer, event))
    session_id = purchase.open_session()
    bystander = _bystander(organizer)

    organizer.ban(_GUEST)

    assert outside.stripe.expired_session_ids() == [session_id]
    _assert_paid_while_banned(organizer, outside, purchase, bystander, 1)


@pytest.mark.parametrize("how", ["blacklist", "member"])
def test_a77_a_pass_buyer_who_is_banned_while_paying_keeps_the_pass(
    organizer: Organizer, outside: Outside, how: str
) -> None:
    """The pass and its tickets stay, and staff get one alert."""
    buyer = _buyer(organizer, how)
    purchase = _reserve_pass(organizer, buyer)
    session_id = purchase.open_session()
    bystander = _bystander(organizer)

    _ban(organizer, buyer, how)

    assert outside.stripe.expired_session_ids() == [session_id]
    _assert_paid_while_banned(organizer, outside, purchase, bystander, 2)
    assert HeldSeriesPass.objects.get(user=buyer).status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE


@pytest.mark.parametrize("how", ["blacklist", "member", None], ids=["blacklisted", "banned-member", "not-banned"])
def test_a78_staff_who_confirm_an_offline_ticket_learn_of_a_ban(organizer: Organizer, how: str | None) -> None:
    """The ticket becomes active, and the answer says whether the holder is banned."""
    event = _event(organizer)
    tier = _tier(organizer, event, "offline")
    buyer = _buyer(organizer, how or "none")
    assert_accepted(buy(buyer, tier))
    ticket = Ticket.objects.get(user=buyer, event=event)
    assert ticket.status == Ticket.TicketStatus.PENDING
    if how:
        _ban(organizer, buyer, how)

    answer = organizer.do("POST", "confirm_ticket_payment", event_id=event.pk, ticket_id=ticket.pk)

    assert answer["holder_banned"] is (how is not None)
    assert_active_tickets(buyer, event)


@pytest.mark.parametrize("ended", ["before-payment-step", "after-payment-step"])
def test_a79_a_payment_goes_through_after_the_membership_ends(organizer: Organizer, ended: str) -> None:
    """A reservation of a member stays valid; a new purchase is refused."""
    events = [_event(organizer, event_type="members-only") for _ in range(2)]
    first, second = (_tier(organizer, event, purchasable_by="members") for event in events)
    member = person("mira")
    organizer.add_member(member)
    purchase = _reserve(first, member)

    def end_membership() -> None:
        organizer.set_member(member, status=OrganizationMember.MembershipStatus.CANCELLED.value)

    if ended == "before-payment-step":
        end_membership()
    session_id = purchase.open_session()
    if ended == "after-payment-step":
        end_membership()

    assert pay(session_id, 1000).status_code == 200

    assert_active_tickets(member, events[0])
    assert_refused(buy(member, second), "membership_inactive")
    assert_no_place(member, events[1])


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "open"])
def test_a80_a_payment_after_a_cancel_with_refunds_is_refunded(
    organizer: Organizer, outside: Outside, cancelled: bool
) -> None:
    """The ticket stays cancelled and the whole amount goes back."""
    event = _event(organizer)
    buyer = person("ana")
    session_id = _reserve(_tier(organizer, event), buyer).open_session()
    if cancelled:
        organizer.set_status(event, "cancelled", refund_tickets=True)

    assert pay(session_id, 1000).status_code == 200

    ticket = Ticket.objects.get(user=buyer, event=event)
    if cancelled:
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        outside.stripe.refund.assert_called_once()
        assert outside.stripe.refund.call_args.kwargs["amount"] == 1000
    else:
        assert ticket.status == Ticket.TicketStatus.ACTIVE
        outside.stripe.refund.assert_not_called()


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "open"])
def test_a81_no_payment_link_after_a_cancel_with_refunds(
    organizer: Organizer, outside: Outside, cancelled: bool
) -> None:
    """A cancelled event gives no payment link."""
    event = _event(organizer)
    purchase = _reserve(_tier(organizer, event), person("ana"))
    if cancelled:
        organizer.set_status(event, "cancelled", refund_tickets=True)

    response = purchase.session_step()

    if cancelled:
        assert response.status_code == 404, response.content
        outside.stripe.create.assert_not_called()
        assert_no_place(purchase.buyer, event)
    else:
        assert "checkout_url" in assert_accepted(response)


def test_a82_a_cancel_without_refunds_releases_every_unpaid_reservation(organizer: Organizer, outside: Outside) -> None:
    """Unpaid reservations end, a late payment is refunded in full and a paid ticket stays."""
    event = _event(organizer)
    online = _tier(organizer, event)
    offline = _tier(organizer, event, "offline", name="At the bank")
    waiting, paying, transferring, paid = (person(name) for name in ("ada", "bo", "cy", "di"))
    purchase = _reserve(online, waiting)
    late_session = _reserve(online, paying).open_session()
    assert_accepted(buy(transferring, offline))
    assert pay(_reserve(online, paid).open_session(), 1000).status_code == 200
    created = outside.stripe.create.call_count

    organizer.set_status(event, "cancelled", refund_tickets=False)

    response = purchase.session_step()
    assert response.status_code == 404, response.content
    assert outside.stripe.create.call_count == created
    assert_no_place(waiting, event)
    assert_no_place(transferring, event)
    assert outside.stripe.expired_session_ids() == [late_session]
    outside.stripe.refund.assert_not_called()

    assert pay(late_session, 1000).status_code == 200

    assert_no_place(paying, event)
    outside.stripe.refund.assert_called_once()
    assert outside.stripe.refund.call_args.kwargs["amount"] == 1000
    assert_active_tickets(paid, event)


@pytest.mark.parametrize("closed", ["before-payment-step", "after-payment-step"])
def test_a83_a_payment_goes_through_after_the_event_closes(organizer: Organizer, closed: str) -> None:
    """A reservation stays valid when the event closes; a new buyer is refused."""
    event = _event(organizer)
    tier = _tier(organizer, event)
    buyer, late = person("ana"), person("ben")
    purchase = _reserve(tier, buyer)
    if closed == "before-payment-step":
        organizer.set_status(event, "closed")
    session_id = purchase.open_session()
    if closed == "after-payment-step":
        organizer.set_status(event, "closed")

    assert pay(session_id, 1000).status_code == 200

    assert_active_tickets(buyer, event)
    assert_refused(buy(late, tier), "event_is_not_open", "wait_for_event_to_open")
    assert_no_place(late, event)
