"""What the guest RSVP and checkout request steps refuse, save and answer, and what confirmation does after them."""

import re
import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from common.tasks import to_safe_email_address
from events.models import (
    DiscountCode,
    Event,
    EventInvitation,
    EventRSVP,
    EventToken,
    EventWaitList,
    Organization,
    SeatHold,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WaitlistOffer,
)
from events.tests.cart_helpers import to_cart
from notifications.models import Notification

pytestmark = pytest.mark.django_db

Capture = t.Callable[..., t.ContextManager[t.Any]]
Send = t.Callable[..., t.Any]

YES = EventRSVP.RsvpStatus.YES
UNKNOWN_EMAIL = "newcomer@example.com"
HOLDER_EMAIL = "holder@example.com"


@pytest.fixture
def send(django_capture_on_commit_callbacks: Capture) -> Send:
    """Make a guest RSVP or checkout request and run its on-commit callbacks."""

    def _send(url: str, data: dict[str, t.Any], client: Client | None = None, link: EventToken | None = None) -> t.Any:
        headers = {"X-Event-Token": str(link.pk)} if link else None
        with django_capture_on_commit_callbacks(execute=True):
            return (client or Client()).post(url, data=data, content_type="application/json", headers=headers)

    return _send


def _rsvp_url(event: Event, answer: str) -> str:
    return reverse("api:guest_rsvp", kwargs={"event_id": event.pk, "answer": answer})


def _checkout_url(event: Event) -> str:
    return reverse("api:guest_multi_tier_checkout", kwargs={"event_id": event.pk})


def _person(email: str) -> dict[str, t.Any]:
    return {"email": email, "first_name": "Guest", "last_name": "Person"}


def _cart(tier: TicketTier, email: str, count: int = 1, **extra: t.Any) -> dict[str, t.Any]:
    tickets = [{"guest_name": f"Holder {i}"} for i in range(count)]
    return to_cart(tier.pk, {**_person(email), "tickets": tickets, **extra})


def _sent_to(*emails: str) -> list[list[str]]:
    """The recipient lists of one outgoing email per address, in order."""
    return [[to_safe_email_address(email)] for email in emails]


def _confirm(email: str) -> t.Any:
    """Confirm with the token from the last email sent to ``email``."""
    message = [m for m in mail.outbox if m.to == _sent_to(email)[0]][-1]
    match = re.search(r"token=([^&\s]+)", str(message.body))
    assert match is not None
    return Client().post(
        reverse("api:confirm_guest_action"), data={"token": match.group(1)}, content_type="application/json"
    )


def _guest(email: str) -> RevelUser:
    return RevelUser.objects.create_user(username=email, email=email, password="", guest=True)


def _attendee(event: Event, email: str = HOLDER_EMAIL) -> RevelUser:
    user = _guest(email)
    EventRSVP.objects.create(event=event, user=user, status=YES)
    return user


def _close_rsvps(event: Event, how: str) -> None:
    if how == "full":
        Event.objects.filter(pk=event.pk).update(max_attendees=1)
    else:
        Event.objects.filter(pk=event.pk).update(rsvp_before=timezone.now() - timedelta(hours=1))


def _link(event: Event) -> EventToken:
    return EventToken.objects.create(event=event, issuer=event.organization.owner, grants_invitation=True, max_uses=1)


def _assert_nothing_saved_for_unknown() -> None:
    assert not RevelUser.objects.filter(email=UNKNOWN_EMAIL).exists()
    assert mail.outbox == []


@pytest.fixture(params=["free_tier", "offline_tier"])
def unpaid_tier(request: pytest.FixtureRequest) -> TicketTier:
    """A free tier and an offline tier."""
    return t.cast(TicketTier, request.getfixturevalue(request.param))


@pytest.mark.parametrize("how", ["full", "deadline"])
@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_attendee_changes_answer_when_rsvps_are_closed(guest_event: Event, send: Send, answer: str, how: str) -> None:
    """A guest with a yes gets the email and the confirmed answer replaces the yes."""
    user = _attendee(guest_event)
    _close_rsvps(guest_event, how)

    response = send(_rsvp_url(guest_event, answer), _person(HOLDER_EMAIL))

    assert response.status_code == 200, response.content
    assert [m.to for m in mail.outbox] == _sent_to(HOLDER_EMAIL)
    assert EventRSVP.objects.get(user=user, event=guest_event).status == YES
    confirmed = _confirm(HOLDER_EMAIL)
    assert confirmed.status_code == 200, confirmed.content
    assert EventRSVP.objects.get(user=user, event=guest_event).status == answer


@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_after_the_deadline_the_answer_is_the_same_for_every_address(
    guest_event: Event, send: Send, answer: str
) -> None:
    """Status and body match for an attendee, an unknown address and a guest without RSVP."""
    _attendee(guest_event)
    bystander = _guest("bystander@example.com")
    _close_rsvps(guest_event, "deadline")
    url = _rsvp_url(guest_event, answer)

    unknown = send(url, _person(UNKNOWN_EMAIL))
    existing = send(url, _person(bystander.email))
    _assert_nothing_saved_for_unknown()
    attendee = send(url, _person(HOLDER_EMAIL))

    assert attendee.status_code == unknown.status_code == existing.status_code == 200
    assert attendee.json() == unknown.json() == existing.json()
    assert attendee.json()["message"]
    assert [m.to for m in mail.outbox] == _sent_to(HOLDER_EMAIL)
    assert not EventRSVP.objects.filter(user=bystander).exists()
    assert EventRSVP.objects.filter(event=guest_event).count() == 1


def test_yes_on_a_full_event_is_refused_alike_with_or_without_a_yes(guest_event: Event, send: Send) -> None:
    """An attendee and an unknown address get the same refusal and no email."""
    _attendee(guest_event)
    _close_rsvps(guest_event, "full")
    url = _rsvp_url(guest_event, "yes")

    attendee = send(url, _person(HOLDER_EMAIL))
    unknown = send(url, _person(UNKNOWN_EMAIL))

    assert attendee.status_code == unknown.status_code == 400, attendee.content
    assert attendee.json() == unknown.json()
    assert attendee.json()["allowed"] is False
    _assert_nothing_saved_for_unknown()
    assert EventRSVP.objects.filter(event=guest_event).count() == 1


@pytest.mark.parametrize(("answer", "status"), [("no", 200), ("yes", 400)])
def test_refused_rsvp_keeps_no_invitation_and_no_link_use(
    guest_event: Event, send: Send, answer: str, status: int
) -> None:
    """A link sent with a refused RSVP stays unused and works once the RSVP is accepted."""
    link = _link(guest_event)
    _close_rsvps(guest_event, "deadline")

    response = send(_rsvp_url(guest_event, answer), _person(UNKNOWN_EMAIL), link=link)

    assert response.status_code == status, response.content
    _assert_nothing_saved_for_unknown()
    assert not EventInvitation.objects.filter(event=guest_event).exists()
    link.refresh_from_db()
    assert link.uses == 0

    Event.objects.filter(pk=guest_event.pk).update(rsvp_before=None)
    accepted = send(_rsvp_url(guest_event, answer), _person(UNKNOWN_EMAIL), link=link)

    assert accepted.status_code == 200, accepted.content
    assert not EventInvitation.objects.filter(event=guest_event).exists()
    link.refresh_from_db()
    assert link.uses == 0

    confirmed = _confirm(UNKNOWN_EMAIL)

    assert confirmed.status_code == 200, confirmed.content
    assert EventInvitation.objects.filter(event=guest_event, user__email=UNKNOWN_EMAIL).exists()
    link.refresh_from_db()
    assert link.uses == 1


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize("closed", [True, False])
def test_link_use_is_the_same_with_or_without_a_yes(guest_event: Event, send: Send, answer: str, closed: bool) -> None:
    """No request uses the link. At the click, only a person who needs the link uses it."""
    attendee = _attendee(guest_event)
    bystander = _guest("bystander@example.com")
    if closed:
        _close_rsvps(guest_event, "deadline")

    for user in (attendee, bystander):
        link = _link(guest_event)
        response = send(_rsvp_url(guest_event, answer), _person(user.email), link=link)

        assert response.status_code == 200, response.content
        link.refresh_from_db()
        assert link.uses == 0
        assert not EventInvitation.objects.filter(event=guest_event).exists()

        if closed and user == bystander:
            continue
        confirmed = _confirm(user.email)

        assert confirmed.status_code == 200, confirmed.content
        assert EventRSVP.objects.get(user=user, event=guest_event).status == answer
        uses = int(user == bystander)
        link.refresh_from_db()
        assert link.uses == uses
        assert EventInvitation.objects.filter(event=guest_event, user=user).count() == uses
        EventInvitation.objects.filter(event=guest_event).delete()


def test_new_guest_can_say_no_to_a_full_event(guest_event: Event, send: Send) -> None:
    """The request sends an email and confirmation saves the no."""
    _attendee(guest_event)
    _close_rsvps(guest_event, "full")

    response = send(_rsvp_url(guest_event, "no"), _person(UNKNOWN_EMAIL))

    assert response.status_code == 200, response.content
    assert [m.to for m in mail.outbox] == _sent_to(UNKNOWN_EMAIL)
    confirmed = _confirm(UNKNOWN_EMAIL)
    assert confirmed.status_code == 200, confirmed.content
    assert EventRSVP.objects.get(event=guest_event, user__email=UNKNOWN_EMAIL).status == "no"


@pytest.mark.parametrize("limit", ["event", "tier"])
def test_cart_over_a_per_person_limit_is_refused(
    guest_event_with_tickets: Event, unpaid_tier: TicketTier, send: Send, limit: str
) -> None:
    """A two-ticket cart over a one-ticket limit saves nothing."""
    _set_limit(unpaid_tier, limit)

    response = send(_checkout_url(guest_event_with_tickets), _cart(unpaid_tier, UNKNOWN_EMAIL, count=2))

    assert response.status_code == 400, response.content
    assert f"for this {limit}" in response.json()["detail"]
    _assert_nothing_saved_for_unknown()
    assert not Ticket.objects.filter(event=guest_event_with_tickets).exists()


def test_sold_out_tier_is_refused(guest_event_with_tickets: Event, unpaid_tier: TicketTier, send: Send) -> None:
    """A sold-out tier answers 429 and saves nothing."""
    TicketTier.objects.filter(pk=unpaid_tier.pk).update(total_quantity=1, quantity_sold=1)

    response = send(_checkout_url(guest_event_with_tickets), _cart(unpaid_tier, UNKNOWN_EMAIL))

    assert response.status_code == 429, response.content
    _assert_nothing_saved_for_unknown()


@pytest.fixture
def seated(organization: Organization, guest_event_with_tickets: Event) -> tuple[TicketTier, VenueSeat]:
    """An offline user-choice tier and one of its seats."""
    venue = Venue.objects.create(organization=organization, name="Hall", capacity=100)
    sector = VenueSector.objects.create(venue=venue, name="Main", capacity=50)
    seat = VenueSeat.objects.create(sector=sector, label="A1", row_label="A", number="1", adjacency_index=0)
    Event.objects.filter(pk=guest_event_with_tickets.pk).update(venue=venue)
    tier = TicketTier.objects.create(
        event=guest_event_with_tickets,
        name="Reserved",
        price=Decimal("10.00"),
        payment_method=TicketTier.PaymentMethod.OFFLINE,
        venue=venue,
        sector=sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
    )
    return tier, seat


def _seat_cart(tier: TicketTier, seat: VenueSeat, email: str, **extra: t.Any) -> dict[str, t.Any]:
    return to_cart(
        tier.pk, {**_person(email), "tickets": [{"guest_name": "Seat Holder", "seat_id": str(seat.id)}], **extra}
    )


def _hold(client: Client, event: Event, seat: VenueSeat) -> None:
    response = client.post(
        f"/api/events/{event.id}/seating/holds", data={"seat_ids": [str(seat.id)]}, content_type="application/json"
    )
    assert response.status_code == 200, response.content


@pytest.mark.parametrize(("taken_by", "status"), [("ticket", 400), ("hold", 409)])
def test_taken_seat_is_refused(
    guest_event_with_tickets: Event, seated: tuple[TicketTier, VenueSeat], send: Send, taken_by: str, status: int
) -> None:
    """A seat with a ticket or another session's hold is refused and saves nothing."""
    tier, seat = seated
    if taken_by == "ticket":
        Ticket.objects.create(
            event=guest_event_with_tickets,
            tier=tier,
            user=_guest(HOLDER_EMAIL),
            seat=seat,
            guest_name="Holder",
            status=Ticket.TicketStatus.ACTIVE,
        )
    else:
        _hold(Client(), guest_event_with_tickets, seat)

    response = send(_checkout_url(guest_event_with_tickets), _seat_cart(tier, seat, UNKNOWN_EMAIL))

    assert response.status_code == status, response.content
    _assert_nothing_saved_for_unknown()


def _set_limit(tier: TicketTier, limit: str) -> None:
    """One ticket per person: for the whole event, or for the tier only."""
    Event.objects.filter(pk=tier.event_id).update(max_tickets_per_user=1 if limit == "event" else None)
    TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=1 if limit == "tier" else None)


def test_request_does_not_show_whether_an_address_is_at_its_limit(
    guest_event_with_tickets: Event, offline_tier: TicketTier, send: Send
) -> None:
    """Both addresses get the same answer and an email; only confirmation counts held tickets."""
    _set_limit(offline_tier, "tier")
    holder = _guest(HOLDER_EMAIL)
    Ticket.objects.create(
        event=guest_event_with_tickets,
        tier=offline_tier,
        user=holder,
        guest_name="Holder",
        status=Ticket.TicketStatus.ACTIVE,
    )
    url = _checkout_url(guest_event_with_tickets)

    at_limit = send(url, _cart(offline_tier, HOLDER_EMAIL))
    unknown = send(url, _cart(offline_tier, UNKNOWN_EMAIL))

    assert at_limit.status_code == unknown.status_code == 200, at_limit.content
    assert at_limit.json() == unknown.json()
    assert at_limit.json()["message"]
    assert [m.to for m in mail.outbox] == _sent_to(HOLDER_EMAIL, UNKNOWN_EMAIL)

    refused = _confirm(HOLDER_EMAIL)
    assert refused.status_code == 400, refused.content
    assert "maximum number of tickets" in refused.json()["detail"]
    assert Ticket.objects.filter(user=holder).count() == 1
    accepted = _confirm(UNKNOWN_EMAIL)
    assert accepted.status_code == 200, accepted.content
    assert Ticket.objects.filter(user__email=UNKNOWN_EMAIL, event=guest_event_with_tickets).count() == 1


def test_online_cart_counts_held_tickets_at_the_request(
    guest_event_with_tickets: Event, online_tier: TicketTier, send: Send
) -> None:
    """An online cart has no confirmation step, so the request refuses a guest who is at the limit."""
    _set_limit(online_tier, "tier")
    holder = _guest(HOLDER_EMAIL)
    Ticket.objects.create(
        event=guest_event_with_tickets,
        tier=online_tier,
        user=holder,
        guest_name="Holder",
        status=Ticket.TicketStatus.ACTIVE,
    )

    response = send(_checkout_url(guest_event_with_tickets), _cart(online_tier, HOLDER_EMAIL))

    assert response.status_code == 400, response.content
    assert "maximum number of tickets for this tier" in response.json()["detail"]
    assert Ticket.objects.filter(user=holder).count() == 1


def _one_use_code(organization: Organization) -> DiscountCode:
    return DiscountCode.objects.create(
        organization=organization,
        code="ONCE",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("50.00"),
        max_uses_per_user=1,
    )


def _used_code_ticket(tier: TicketTier, code: DiscountCode) -> RevelUser:
    """A guest who holds a ticket that used ``code``, on an event without a ticket limit."""
    Event.objects.filter(pk=tier.event_id).update(max_tickets_per_user=None)
    holder = _guest(HOLDER_EMAIL)
    Ticket.objects.create(
        event=tier.event,
        tier=tier,
        user=holder,
        guest_name="Holder",
        status=Ticket.TicketStatus.ACTIVE,
        discount_code=code,
    )
    return holder


def test_request_does_not_show_whether_an_address_used_a_code(
    organization: Organization, guest_event_with_tickets: Event, offline_tier: TicketTier, send: Send
) -> None:
    """Both addresses get the same answer and an email; only confirmation counts the earlier use."""
    code = _one_use_code(organization)
    holder = _used_code_ticket(offline_tier, code)
    url = _checkout_url(guest_event_with_tickets)

    used = send(url, _cart(offline_tier, HOLDER_EMAIL, discount_code=code.code))
    unknown = send(url, _cart(offline_tier, UNKNOWN_EMAIL, discount_code=code.code))

    assert used.status_code == unknown.status_code == 200, used.content
    assert used.json() == unknown.json()
    assert [m.to for m in mail.outbox] == _sent_to(HOLDER_EMAIL, UNKNOWN_EMAIL)

    refused = _confirm(HOLDER_EMAIL)
    assert refused.status_code == 400, refused.content
    assert "already used this discount code" in refused.json()["detail"]
    assert Ticket.objects.filter(user=holder).count() == 1
    accepted = _confirm(UNKNOWN_EMAIL)
    assert accepted.status_code == 200, accepted.content
    assert Ticket.objects.get(user__email=UNKNOWN_EMAIL).discount_code == code


def test_cart_over_the_code_limit_is_refused(
    organization: Organization, guest_event_with_tickets: Event, offline_tier: TicketTier, send: Send
) -> None:
    """A two-ticket cart with a one-use code saves nothing."""
    code = _one_use_code(organization)
    Event.objects.filter(pk=guest_event_with_tickets.pk).update(max_tickets_per_user=None)

    response = send(
        _checkout_url(guest_event_with_tickets), _cart(offline_tier, UNKNOWN_EMAIL, count=2, discount_code=code.code)
    )

    assert response.status_code == 400, response.content
    assert "discount code" in response.json()["detail"]
    _assert_nothing_saved_for_unknown()


@pytest.mark.parametrize("percentage", ["50.00", "100.00"])
def test_online_cart_counts_earlier_code_uses_at_the_request(
    organization: Organization, guest_event_with_tickets: Event, online_tier: TicketTier, send: Send, percentage: str
) -> None:
    """An online cart with a code the guest already used is refused at the request, also when the code covers it all."""
    code = _one_use_code(organization)
    code.discount_value = Decimal(percentage)
    code.save()
    holder = _used_code_ticket(online_tier, code)

    response = send(_checkout_url(guest_event_with_tickets), _cart(online_tier, HOLDER_EMAIL, discount_code=code.code))

    assert response.status_code == 400, response.content
    assert "already used this discount code" in response.json()["detail"]
    assert Ticket.objects.filter(user=holder).count() == 1


@pytest.mark.parametrize("existing", [False, True], ids=["new-guest", "existing-guest"])
def test_refused_checkout_keeps_no_invitation_and_no_link_use(
    guest_event_with_tickets: Event, unpaid_tier: TicketTier, send: Send, existing: bool
) -> None:
    """A link sent with a sold-out cart stays unused and works once there is room."""
    if existing:
        _guest(UNKNOWN_EMAIL)
    link = _link(guest_event_with_tickets)
    TicketTier.objects.filter(pk=unpaid_tier.pk).update(total_quantity=1, quantity_sold=1)
    url = _checkout_url(guest_event_with_tickets)

    refused = send(url, _cart(unpaid_tier, UNKNOWN_EMAIL), link=link)

    assert refused.status_code == 429, refused.content
    assert RevelUser.objects.filter(email=UNKNOWN_EMAIL).exists() is existing
    assert not EventInvitation.objects.filter(event=guest_event_with_tickets).exists()
    link.refresh_from_db()
    assert link.uses == 0
    assert mail.outbox == []

    TicketTier.objects.filter(pk=unpaid_tier.pk).update(total_quantity=2)
    accepted = send(url, _cart(unpaid_tier, UNKNOWN_EMAIL), link=link)

    assert accepted.status_code == 200, accepted.content
    assert not EventInvitation.objects.filter(event=guest_event_with_tickets).exists()
    link.refresh_from_db()
    assert link.uses == 0

    confirmed = _confirm(UNKNOWN_EMAIL)

    assert confirmed.status_code == 200, confirmed.content
    assert EventInvitation.objects.filter(event=guest_event_with_tickets, user__email=UNKNOWN_EMAIL).exists()
    link.refresh_from_db()
    assert link.uses == 1


def test_request_leaves_hold_and_code_untouched_until_confirmation(
    organization: Organization, guest_event_with_tickets: Event, seated: tuple[TicketTier, VenueSeat], send: Send
) -> None:
    """The request writes no ticket or usage; confirmation consumes the hold and the code."""
    tier, seat = seated
    code = DiscountCode.objects.create(
        organization=organization,
        code="HALF",
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("50.00"),
    )
    client = Client()
    _hold(client, guest_event_with_tickets, seat)
    hold = SeatHold.objects.get(event=guest_event_with_tickets, seat=seat)
    notifications = Notification.objects.count()

    response = send(
        _checkout_url(guest_event_with_tickets),
        _seat_cart(tier, seat, UNKNOWN_EMAIL, discount_code=code.code),
        client=client,
    )

    assert response.status_code == 200, response.content
    assert not Ticket.objects.filter(event=guest_event_with_tickets).exists()
    tier.refresh_from_db()
    assert tier.quantity_sold == 0
    code.refresh_from_db()
    assert code.times_used == 0
    kept = SeatHold.objects.get(pk=hold.pk)
    assert (kept.guest_session, kept.expires_at) == (hold.guest_session, hold.expires_at)
    assert Notification.objects.count() == notifications
    assert [m.to for m in mail.outbox] == _sent_to(UNKNOWN_EMAIL)

    confirmed = _confirm(UNKNOWN_EMAIL)

    assert confirmed.status_code == 200, confirmed.content
    ticket = Ticket.objects.get(event=guest_event_with_tickets)
    assert (ticket.seat, ticket.discount_code, ticket.price_paid) == (seat, code, Decimal("5.00"))
    code.refresh_from_db()
    assert code.times_used == 1
    assert not SeatHold.objects.filter(pk=hold.pk).exists()


def test_request_leaves_the_waitlist_offer_pending_until_confirmation(
    guest_event_with_tickets: Event, unpaid_tier: TicketTier, send: Send
) -> None:
    """The offer and waitlist entry change only at confirmation."""
    user = _guest(HOLDER_EMAIL)
    entry = EventWaitList.objects.create(event=guest_event_with_tickets, user=user)
    offer = WaitlistOffer.objects.create(
        event=guest_event_with_tickets,
        user=user,
        expires_at=timezone.now() + timedelta(hours=2),
        batch_id=uuid.uuid4(),
    )
    before = WaitlistOffer.objects.filter(pk=offer.pk).values().get()
    notifications = Notification.objects.count()

    response = send(_checkout_url(guest_event_with_tickets), _cart(unpaid_tier, HOLDER_EMAIL))

    assert response.status_code == 200, response.content
    assert WaitlistOffer.objects.filter(pk=offer.pk).values().get() == before
    assert EventWaitList.objects.filter(pk=entry.pk).exists()
    assert not Ticket.objects.filter(event=guest_event_with_tickets).exists()
    unpaid_tier.refresh_from_db()
    assert unpaid_tier.quantity_sold == 0
    assert Notification.objects.count() == notifications
    assert [m.to for m in mail.outbox] == _sent_to(HOLDER_EMAIL)

    confirmed = _confirm(HOLDER_EMAIL)

    assert confirmed.status_code == 200, confirmed.content
    offer.refresh_from_db()
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.CLAIMED
    assert Ticket.objects.filter(event=guest_event_with_tickets, user=user).count() == 1
