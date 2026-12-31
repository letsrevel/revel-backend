"""Sales windows, limits per person, full events and the waitlist."""

import typing as t
import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    Answer,
    act,
    assert_accepted,
    assert_active_tickets,
    assert_guest_left_no_trace,
    assert_no_place,
    assert_refused,
    buy,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    join_waitlist,
    places,
    rsvp,
    run_job,
    status_of,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventRSVP,
    EventSeatOverride,
    EventWaitList,
    OrganizationMember,
    Payment,
    PriceCategory,
    SeatHold,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WaitlistOffer,
)
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import guest_session_step, pay
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db

GUEST = "gwen@example.com"
OTHER_GUEST = "gale@example.com"


def _ticketed(organizer: Organizer, **fields: t.Any) -> Event:
    return organizer.event(requires_ticket=True, **{"max_tickets_per_user": None, **fields})


def _move(event: Event, **fields: t.Any) -> None:
    Event.objects.filter(pk=event.pk).update(**fields)


def _mails_to(email: str) -> int:
    return len([message for message in mail.outbox if email in message.to])


def _offered(event: Event) -> set[t.Any]:
    pending = WaitlistOffer.objects.filter(event=event, status=WaitlistOffer.WaitlistOfferStatus.PENDING)
    return set(pending.values_list("user_id", flat=True))


def _assert_refused_when_full(response: t.Any, invited: bool) -> None:
    """A full event refuses at the eligibility step (400), or for an invited person at the checkout (429)."""
    if invited:
        assert response.status_code in (400, 429), response.content
    else:
        assert_refused(response, "event_is_full")


def _assert_detail(response: t.Any, status: int, detail: str) -> None:
    assert response.status_code == status, response.content
    assert response.json()["detail"] == detail


# ---- the invitation that may exceed capacity ----


def _invited(organizer: Organizer, event: Event, name: str = "ivy") -> RevelUser:
    user = person(name)
    organizer.invite(event, user.email, overrides_max_attendees=True)
    return user


def _full_event(organizer: Organizer, **tier_fields: t.Any) -> tuple[Event, TicketTier]:
    """One place, and somebody has it."""
    event = _ticketed(organizer, max_attendees=1)
    tier = organizer.tier(event, **tier_fields)
    assert_accepted(buy(person("first"), tier))
    return event, tier


@pytest.mark.parametrize("invited", [True, False], ids=["invited", "not-invited"])
@pytest.mark.parametrize("room", [True, False], ids=["room", "full"])
def test_a29_the_invitation_gives_no_cart_of_two_on_a_full_event(
    organizer: Organizer, invited: bool, room: bool
) -> None:
    """Two tickets need two free places, with and without the invitation."""
    event = _ticketed(organizer, max_attendees=3 if room else 1)
    tier = organizer.tier(event)
    assert_accepted(buy(person("first"), tier))
    buyer = _invited(organizer, event) if invited else person("ben")

    response = buy(buyer, tier, 2)

    if room:
        assert_accepted(response)
        assert_active_tickets(buyer, event, 2)
    else:
        _assert_refused_when_full(response, invited)
        assert_no_place(buyer, event)


@pytest.mark.parametrize("invited", [True, False], ids=["invited", "not-invited"])
@pytest.mark.parametrize("room", [True, False], ids=["room", "full-area"])
def test_a29_the_capacity_of_a_standing_area_stays(organizer: Organizer, invited: bool, room: bool) -> None:
    """A full standing area refuses one ticket although the event has room."""
    hall = organizer.hall(seats=0, capacity=2 if room else 1)
    event = _ticketed(organizer, max_attendees=10, venue_id=hall.venue_id)
    tier = organizer.tier(event, venue_id=hall.venue_id, sector_id=hall.sector_id)
    assert_accepted(buy(person("first"), tier))
    buyer = _invited(organizer, event) if invited else person("ben")

    response = buy(buyer, tier)

    if room:
        assert_accepted(response)
        assert_active_tickets(buyer, event)
    else:
        _assert_detail(response, 429, "This sector is full.")
        assert_no_place(buyer, event)


def _seated_event(organizer: Organizer, *, places_: int, **fields: t.Any) -> tuple[Event, TicketTier, list[str]]:
    """A seated event with ``places_`` places; one seat is sold."""
    hall = organizer.hall()
    event = _ticketed(organizer, max_attendees=places_, venue_id=hall.venue_id, **fields)
    tier = organizer.tier(event, seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    assert_accepted(_buy_seat(person("first"), tier, hall.seat_ids[0]))
    return event, tier, hall.seat_ids[1:]


def _buy_seat(buyer: RevelUser, tier: TicketTier, seat_id: str) -> t.Any:
    cart = to_cart(tier, {"tickets": [{"guest_name": "Holder", "seat_id": seat_id}]})
    return act(buyer, "POST", "multi_tier_checkout", cart, event_id=tier.event_id)


@pytest.mark.parametrize("invited", [True, False], ids=["invited", "not-invited"])
@pytest.mark.parametrize("room", [True, False], ids=["room", "full"])
def test_a29_the_invitation_gives_no_seat_on_a_full_event(organizer: Organizer, invited: bool, room: bool) -> None:
    """A ticket with a seat stays refused when the event is full."""
    event, tier, seats = _seated_event(organizer, places_=2 if room else 1)
    buyer = _invited(organizer, event) if invited else person("ben")

    response = _buy_seat(buyer, tier, seats[0])

    if room:
        assert_accepted(response)
        assert_active_tickets(buyer, event)
    else:
        _assert_refused_when_full(response, invited)
        assert_no_place(buyer, event)


def test_a29_the_invitation_gives_one_ticket_over_the_event_maximum(organizer: Organizer) -> None:
    """An invited person gets one ticket without a seat on a full event."""
    event, tier = _full_event(organizer)
    assert_refused(buy(person("ben"), tier), "event_is_full")
    buyer = _invited(organizer, event)

    response = buy(buyer, tier)

    assert_accepted(response)
    assert places(buyer, event) == (1, 0)


def test_a29_the_invitation_gives_one_ticket_over_the_tier_quantity(organizer: Organizer) -> None:
    """An invited person gets one ticket without a seat of a sold out ticket type."""
    event = _ticketed(organizer)
    tier = organizer.tier(event, total_quantity=1)
    assert_accepted(buy(person("first"), tier))
    assert buy(person("ben"), tier).status_code == 429
    buyer = _invited(organizer, event)

    response = buy(buyer, tier)

    assert_accepted(response)
    assert places(buyer, event) == (1, 0)


def test_a29_the_invitation_gives_only_one_ticket_over_the_limit(organizer: Organizer) -> None:
    """After the one ticket over the limit, a second one is refused."""
    event, tier = _full_event(organizer)
    buyer = _invited(organizer, event)

    first = buy(buyer, tier)
    second = buy(buyer, tier)

    assert second.status_code in (400, 429), second.content
    assert_accepted(first)
    assert places(buyer, event) == (1, 0)


def test_a29_the_status_of_a_full_seated_event_says_full_to_the_invited_person(organizer: Organizer) -> None:
    """With only seated tickets, the invited person reads that the event is full."""
    event, _tier, _seats = _seated_event(organizer, places_=1)
    assert status_of(person("ben"), event)["reason_code"] == "event_is_full"
    buyer = _invited(organizer, event)

    status = status_of(buyer, event)

    assert (status["allowed"], status.get("reason_code")) == (False, "event_is_full")


def test_a29_the_waitlist_of_a_full_seated_event_accepts_the_invited_person(organizer: Organizer) -> None:
    """With only seated tickets, the invited person can join the waitlist."""
    event, _tier, _seats = _seated_event(organizer, places_=1, waitlist_open=True)
    assert_accepted(join_waitlist(person("ben"), event))
    buyer = _invited(organizer, event)

    response = join_waitlist(buyer, event)

    assert_accepted(response)


# ---- paused and closed sales ----


def _closed_sales(state: str) -> tuple[dict[str, t.Any], str]:
    """Tier fields that close the sales, and the message of the refusal."""
    day = timedelta(days=1)
    if state == "paused":
        return {"sales_paused": True}, "Ticket sales are paused."
    window = {"sales_start_at": timezone.now() + day} if state == "not-started" else {}
    if state == "ended":
        window = {"sales_start_at": timezone.now() - 2 * day, "sales_end_at": timezone.now() - day}
    return {key: value.isoformat() for key, value in window.items()}, "You're outside of the sale window."


@pytest.mark.parametrize("state", ["paused", "not-started", "ended"])
def test_a40_closed_sales_refuse_a_signed_in_buyer(organizer: Organizer, state: str) -> None:
    """A paused ticket or a ticket outside its sales dates is refused; an open one is sold."""
    fields, message = _closed_sales(state)
    event = _ticketed(organizer)
    closed, open_ = organizer.tier(event, **fields), organizer.tier(event, name="Open")
    ana = person("ana")

    _assert_detail(buy(ana, closed), 403, message)
    assert_no_place(ana, event)

    assert_accepted(buy(ana, open_))
    assert_active_tickets(ana, event)


@pytest.mark.parametrize("state", ["paused", "not-started", "ended"])
def test_a40_closed_sales_refuse_a_guest_before_any_email(organizer: Organizer, state: str) -> None:
    """A guest is refused at once and gets no email."""
    fields, message = _closed_sales(state)
    event = _ticketed(organizer, can_attend_without_login=True)
    closed, open_ = organizer.tier(event, **fields), organizer.tier(event, name="Open")

    _assert_detail(guest_buy(GUEST, closed), 403, message)
    assert_guest_left_no_trace(GUEST, event)

    assert_accepted(guest_buy(GUEST, open_))
    assert_accepted(confirm_from_email(GUEST))
    assert_active_tickets(GUEST, event)


@pytest.mark.parametrize("other_tier", [False, True], ids=["alone", "next-to-an-undated-tier"])
def test_a41_a_start_date_without_an_end_date_stops_at_the_event_start(organizer: Organizer, other_tier: bool) -> None:
    """After the event starts, such a ticket is sold only while another ticket type is on sale."""
    event = _ticketed(organizer)
    dated = organizer.tier(event, sales_start_at=(timezone.now() - timedelta(days=1)).isoformat())
    if other_tier:
        organizer.tier(event, name="Undated")
    _move(event, start=timezone.now() - timedelta(hours=1), end=timezone.now() + timedelta(hours=2))
    ana = person("ana")

    response = buy(ana, dated)

    if other_tier:
        assert_accepted(response)
        assert_active_tickets(ana, event)
    else:
        assert_refused(response, "no_tickets_on_sale")
        assert_no_place(ana, event)


# ---- limits per person ----


@pytest.mark.parametrize("limit", [1, 2], ids=["at-the-limit", "below-the-limit"])
def test_a42_the_limit_of_a_tier_counts_the_tickets_of_that_tier(organizer: Organizer, limit: int) -> None:
    """A person cannot get more tickets of one type than its limit."""
    event = _ticketed(organizer)
    tier = organizer.tier(event, max_tickets_per_user=limit)
    other = organizer.tier(event, name="Other")
    ana = person("ana")
    assert_accepted(buy(ana, tier))

    response = buy(ana, tier)

    if limit == 2:
        assert_accepted(response)
        assert_active_tickets(ana, event, 2)
    else:
        assert response.status_code == 400, response.content
        assert "for this tier" in response.json()["detail"]
        assert_active_tickets(ana, event, 1)
        assert_accepted(buy(ana, other))


@pytest.mark.parametrize("limit", [1, 2], ids=["at-the-limit", "below-the-limit"])
def test_a42_the_limit_of_the_event_counts_across_tiers(organizer: Organizer, limit: int) -> None:
    """A person cannot get more tickets for one event than its limit, whatever the types."""
    event = _ticketed(organizer, max_tickets_per_user=limit)
    tier, other = organizer.tier(event), organizer.tier(event, name="Other")
    ana = person("ana")
    assert_accepted(buy(ana, tier))

    response = buy(ana, other)

    if limit == 2:
        assert_accepted(response)
        assert_active_tickets(ana, event, 2)
    else:
        assert response.status_code == 400, response.content
        assert "for this event" in response.json()["detail"]
        assert_active_tickets(ana, event, 1)


# ---- guests: refused at once ----


@pytest.mark.parametrize("limit", ["tier", "event"])
def test_a43_a_guest_cart_over_the_limit_is_refused_at_once(organizer: Organizer, limit: str) -> None:
    """A guest who asks for too many tickets gets no email, and nothing is saved."""
    per_event = 1 if limit == "event" else None
    event = _ticketed(organizer, can_attend_without_login=True, max_tickets_per_user=per_event)
    tier = organizer.tier(event, max_tickets_per_user=1 if limit == "tier" else None)

    response = guest_buy(GUEST, tier, 2)

    assert response.status_code == 400, response.content
    assert f"for this {limit}" in response.json()["detail"]
    assert_guest_left_no_trace(GUEST, event)

    assert_accepted(guest_buy(GUEST, tier))
    assert_accepted(confirm_from_email(GUEST))
    assert_active_tickets(GUEST, event)


@pytest.mark.parametrize("quantity", [1, 2], ids=["sold-out", "one-left"])
def test_a43_a_guest_is_refused_at_once_on_a_sold_out_free_tier(organizer: Organizer, quantity: int) -> None:
    """A guest who asks for a sold out ticket gets no email, and nothing is saved."""
    event = _ticketed(organizer, can_attend_without_login=True)
    tier = organizer.tier(event, total_quantity=quantity)
    assert_accepted(buy(person("first"), tier))

    response = guest_buy(GUEST, tier)

    if quantity == 2:
        assert_accepted(response)
        assert_accepted(confirm_from_email(GUEST))
        assert_active_tickets(GUEST, event)
    else:
        assert response.status_code == 429, response.content
        assert_guest_left_no_trace(GUEST, event)


@pytest.mark.parametrize("answer", ["yes", "no", "maybe"])
def test_a44_a_guest_cannot_rsvp_to_a_ticketed_event(organizer: Organizer, answer: Answer) -> None:
    """The refusal names the ticket, and no email goes out."""
    ticketed = _ticketed(organizer, can_attend_without_login=True)
    organizer.tier(ticketed)
    plain = organizer.event(can_attend_without_login=True)

    response = guest_rsvp(GUEST, ticketed, answer)

    assert response.status_code == 400, response.content
    assert response.json()["reason_code"] == "requires_ticket"
    assert_guest_left_no_trace(GUEST, ticketed)

    assert_accepted(guest_rsvp(GUEST, plain, answer))
    assert_accepted(confirm_from_email(GUEST))
    assert EventRSVP.objects.get(event=plain, user__email=GUEST).status == answer


# ---- yes can become no ----


def test_a45_a_yes_can_become_no_on_a_full_event_and_frees_the_place(organizer: Organizer) -> None:
    """The place of a person who says no goes to the next person."""
    event = organizer.event(max_attendees=1)
    ana, ben = person("ana"), person("ben")
    assert_accepted(rsvp(ana, event))
    assert_refused(rsvp(ben, event), "event_is_full")
    assert_no_place(ben, event)

    assert_accepted(rsvp(ana, event, "no"))

    assert_no_place(ana, event)
    assert_accepted(rsvp(ben, event))
    assert places(ben, event) == (0, 1)


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize("closed", ["full", "deadline"])
def test_a46_a_guest_yes_can_change_when_rsvps_are_closed(
    organizer: Organizer, answer: t.Literal["no", "maybe"], closed: str
) -> None:
    """A guest with a yes can say no or maybe on a full event and after the deadline."""
    event = organizer.event(can_attend_without_login=True, max_attendees=1 if closed == "full" else 0)
    assert_accepted(guest_rsvp(GUEST, event))
    assert_accepted(confirm_from_email(GUEST))
    if closed == "deadline":
        _move(event, rsvp_before=timezone.now() - timedelta(hours=1))
    reason = "event_is_full" if closed == "full" else "rsvp_deadline_passed"
    refused = guest_rsvp(OTHER_GUEST, event)
    assert (refused.status_code, refused.json()["reason_code"]) == (400, reason), refused.content
    assert_guest_left_no_trace(OTHER_GUEST, event)

    assert_accepted(guest_rsvp(GUEST, event, answer))
    assert EventRSVP.objects.get(event=event, user__email=GUEST).status == "yes"
    assert_accepted(confirm_from_email(GUEST))

    assert EventRSVP.objects.get(event=event, user__email=GUEST).status == answer
    assert_no_place(GUEST, event)
    if closed == "full":
        assert_accepted(guest_rsvp(OTHER_GUEST, event))
        assert_accepted(confirm_from_email(OTHER_GUEST))
        assert places(OTHER_GUEST, event) == (0, 1)


# ---- sold out tiers and the waitlist ----


@pytest.mark.parametrize("quantity", [1, 2], ids=["sold-out", "one-left"])
def test_a48_sold_out_tiers_refuse_the_checkout(organizer: Organizer, quantity: int) -> None:
    """When all ticket types are sold out, the checkout answers that."""
    event = _ticketed(organizer, max_attendees=10, waitlist_open=True)
    tier = organizer.tier(event, total_quantity=quantity)
    assert_accepted(buy(person("first"), tier))
    ben = person("ben")

    response = buy(ben, tier)

    if quantity == 2:
        assert_accepted(response)
        assert_active_tickets(ben, event)
    else:
        _assert_detail(response, 429, "This ticket tier is sold out.")
        assert_no_place(ben, event)


@pytest.mark.parametrize("event_places", [10, 1], ids=["event-has-room", "event-full"])
def test_a48_the_waitlist_opens_only_when_the_event_is_full(organizer: Organizer, event_places: int) -> None:
    """Sold out ticket types alone do not open the waitlist."""
    event = _ticketed(organizer, max_attendees=event_places, waitlist_open=True)
    tier = organizer.tier(event, total_quantity=1)
    assert_accepted(buy(person("first"), tier))
    ben = person("ben")

    response = join_waitlist(ben, event)

    if event_places == 1:
        assert_accepted(response)
    else:
        assert response.status_code == 409, response.content
    assert EventWaitList.objects.filter(event=event, user=ben).exists() is (event_places == 1)


def test_a49_an_offer_holds_one_place_for_one_ticket(organizer: Organizer) -> None:
    """The person with the offer gets one ticket, not two; a person without an offer gets none."""
    event = _ticketed(organizer, max_attendees=1)
    tier = organizer.tier(event)
    holder, waiter, stranger = person("holder"), person("waiter"), person("stranger")
    assert_accepted(buy(holder, tier))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(waiter, event))
    ticket = Ticket.objects.get(user=holder, event=event)
    organizer.do("POST", "cancel_ticket", event_id=event.pk, ticket_id=ticket.pk)
    assert _offered(event) == {waiter.pk}

    assert_refused(buy(stranger, tier), "spots_reserved_for_waitlist", "join_waitlist")
    assert_no_place(stranger, event)
    _assert_detail(buy(waiter, tier, 2), 400, "Only 1 spot(s) remaining for this event.")
    assert_no_place(waiter, event)

    assert_accepted(buy(waiter, tier))
    assert_active_tickets(waiter, event)


def test_a50_a_person_on_the_waitlist_without_an_offer_waits(organizer: Organizer) -> None:
    """A reserved place goes only to the person with the offer."""
    event = organizer.event(max_attendees=1)
    holder, first, second = person("holder"), person("first"), person("second")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(first, event))
    assert_accepted(join_waitlist(second, event))
    assert_accepted(rsvp(holder, event, "no"))
    assert _offered(event) == {first.pk}

    assert_refused(rsvp(second, event), "on_waitlist_waiting_for_batch", "wait_for_open_spot")
    assert_no_place(second, event)

    assert_accepted(rsvp(first, event))
    assert places(first, event) == (0, 1)


@pytest.mark.parametrize("ended", [True, False], ids=["membership-ended", "still-a-member"])
def test_a51_an_ended_membership_passes_the_offer_to_the_next_member(organizer: Organizer, ended: bool) -> None:
    """The place goes to the next member, and the person keeps the waitlist entry."""
    event = organizer.event(max_attendees=1, event_type="members-only")
    holder, first, second = person("holder"), person("first"), person("second")
    for member in (holder, first, second):
        organizer.add_member(member)
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(first, event))
    assert_accepted(join_waitlist(second, event))
    if ended:
        organizer.set_member(first, status=OrganizationMember.MembershipStatus.CANCELLED.value)

    assert_accepted(rsvp(holder, event, "no"))

    winner = second if ended else first
    assert _offered(event) == {winner.pk}
    assert EventWaitList.objects.filter(event=event, user=first).exists()
    loser = first if ended else second
    refused = rsvp(loser, event)
    assert refused.status_code == 400, refused.content
    assert_no_place(loser, event)
    assert_accepted(rsvp(winner, event))


# ---- answers that are the same for every address ----


def test_a97_a_no_after_the_deadline_gets_one_answer_for_every_address(organizer: Organizer) -> None:
    """Only the guest with a yes gets an email; the answers are the same."""
    event = organizer.event(can_attend_without_login=True)
    assert_accepted(guest_rsvp(GUEST, event))
    assert_accepted(confirm_from_email(GUEST))
    _move(event, rsvp_before=timezone.now() - timedelta(hours=1))
    before = _mails_to(GUEST)

    unknown = guest_rsvp(OTHER_GUEST, event, "no")
    attendee = guest_rsvp(GUEST, event, "no")

    assert unknown.status_code == attendee.status_code == 200, unknown.content
    assert unknown.json() == attendee.json()
    assert _mails_to(GUEST) == before + 1
    assert_guest_left_no_trace(OTHER_GUEST, event)


@pytest.mark.parametrize("method", ["free", "offline", "at_the_door"])
def test_a98_a_guest_at_the_limit_learns_it_from_the_email_link(organizer: Organizer, method: str) -> None:
    """The request answers as for a new address; the confirmation refuses."""
    event = _ticketed(organizer, can_attend_without_login=True, max_tickets_per_user=1)
    tier = organizer.tier(event, payment_method=method, price="0" if method == "free" else "10")
    assert_accepted(guest_buy(GUEST, tier))
    assert_accepted(confirm_from_email(GUEST))
    before = _mails_to(GUEST)

    at_limit = guest_buy(GUEST, tier)
    unknown = guest_buy(OTHER_GUEST, tier)

    assert at_limit.status_code == unknown.status_code == 200, at_limit.content
    assert at_limit.json() == unknown.json()
    assert _mails_to(GUEST) == before + 1
    refused = confirm_from_email(GUEST)
    assert refused.status_code == 400, refused.content
    assert "maximum number of tickets" in refused.json()["detail"]
    assert places(GUEST, event) == (1, 0)
    assert_accepted(confirm_from_email(OTHER_GUEST))
    assert places(OTHER_GUEST, event) == (1, 0)


def test_a98_a_guest_at_the_limit_is_refused_at_once_for_an_online_cart(
    organizer: Organizer,
) -> None:
    """An online cart has no email step, so the request refuses."""
    organizer.take_online_payments()
    event = _ticketed(organizer, can_attend_without_login=True, max_tickets_per_user=1)
    tier = organizer.tier(event, payment_method="online", price="10")
    reservation = assert_accepted(guest_buy(GUEST, tier))["reservation_id"]
    assert_accepted(guest_session_step(reservation))
    session_id = Payment.objects.get(reservation_id=reservation).stripe_session_id
    assert pay(session_id, 1000).status_code == 200
    assert_active_tickets(GUEST, event)
    before = _mails_to(GUEST)

    response = guest_buy(GUEST, tier)

    assert response.status_code == 400, response.content
    assert "maximum number of tickets for this event" in response.json()["detail"]
    assert _mails_to(GUEST) == before
    assert_active_tickets(GUEST, event)
    assert_accepted(guest_buy(OTHER_GUEST, tier))


# ---- the waitlist of staff and of cancelled events ----


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "open"])
def test_a102_a_cancelled_event_offers_no_place(organizer: Organizer, cancelled: bool) -> None:
    """A place that becomes free on a cancelled event gives no offer and no notice."""
    event = organizer.event(max_attendees=1)
    holder, waiter = person("holder"), person("waiter")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(waiter, event))
    if cancelled:
        organizer.set_status(event, "cancelled")
    answer = EventRSVP.objects.get(event=event, user=holder)

    organizer.do("PUT", "update_rsvp", {"status": "no", "note": ""}, event_id=event.pk, rsvp_id=answer.pk)

    assert _offered(event) == (set() if cancelled else {waiter.pk})
    notices = Notification.objects.filter(user=waiter, notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)
    assert notices.exists() is not cancelled


def test_a106_staff_offer_a_place_only_to_a_person_who_can_attend(organizer: Organizer) -> None:
    """A person whose membership ended gets no offer by hand; a member does."""
    event = organizer.event(max_attendees=1, event_type="members-only")
    holder, former, member = person("holder"), person("former"), person("member")
    for user in (holder, former, member):
        organizer.add_member(user)
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    assert_accepted(join_waitlist(former, event))
    assert_accepted(join_waitlist(member, event))
    # A closed waitlist makes no offer by itself, so the offers below are the only ones.
    organizer.do("PATCH", "update_waitlist_settings", {"waitlist_open": False}, event_id=event.pk)
    organizer.set_member(former, status=OrganizationMember.MembershipStatus.CANCELLED.value)
    assert_accepted(rsvp(holder, event, "no"))
    assert _offered(event) == set()

    def offer(user: RevelUser) -> t.Any:
        entry = EventWaitList.objects.get(event=event, user=user)
        payload = {"waitlist_entry_id": str(entry.pk)}
        return act(organizer.owner, "POST", "create_waitlist_offer", payload, event_id=event.pk)

    _assert_detail(offer(former), 400, "Only members are allowed.")
    assert _offered(event) == set()

    assert_accepted(offer(member))
    assert _offered(event) == {member.pk}


# ---- the tier list of a person with a waitlist offer ----


def _offer(event: Event, user: RevelUser, **fields: t.Any) -> None:
    fields = {"expires_at": timezone.now() + timedelta(days=1), **fields}
    WaitlistOffer.objects.create(event=event, user=user, batch_id=uuid.uuid4(), **fields)


@pytest.mark.parametrize(
    ("case", "sells"),
    [
        ("plain", True),
        ("holds-a-ticket", True),
        ("seated", True),
        ("seated-in-a-full-sector", True),
        ("invited-and-tier-sold-out", True),
        ("invited-and-holds-a-ticket", True),
        ("within-the-limits", True),
        ("cancelled-ticket-within-the-limits", True),
        ("tier-sold-out", False),
        ("group", False),
        ("full-sector", False),
        ("event-limit-reached", False),
        ("tier-limit-reached", False),
        ("expired", False),
        ("revoked", False),
        ("cutoff", False),
    ],
)
def test_the_tier_list_and_the_checkout_agree_for_a_person_with_an_offer(
    organizer: Organizer, case: str, sells: bool
) -> None:
    """On a full event the tier list marks a tier exactly when the checkout sells one ticket of it to the holder."""
    seated = case.startswith("seated")
    group = case == "group"
    in_a_sector = seated or case == "full-sector"
    tier_fields: dict[str, t.Any] = {}
    event_fields: dict[str, t.Any] = {"max_attendees": 2 if group else 1}
    seats: list[str] = []
    if in_a_sector:
        capacity = {"capacity": 1} if case.endswith("full-sector") else {}
        hall = organizer.hall(seats=3 if seated else 0, **capacity)
        seats = hall.seat_ids
        event_fields["venue_id"] = hall.venue_id
        tier_fields = {"sector_id": hall.sector_id, "venue_id": hall.venue_id}
        if seated:
            tier_fields["seat_assignment_mode"] = "user_choice"
    if case.endswith("tier-sold-out"):
        tier_fields["total_quantity"] = 1
    if group:
        tier_fields["people_per_ticket"] = 2
    event = _ticketed(organizer, **event_fields)
    tier = organizer.tier(event, **tier_fields)
    first = person("first")
    assert_accepted(_buy_seat(first, tier, seats[0]) if seated else buy(first, tier, 2 if group else 1))

    buyer = person("holder")
    if case.startswith("invited"):
        organizer.invite(event, buyer.email, overrides_max_attendees=True)
    if case.endswith("holds-a-ticket") or case.endswith("limit-reached"):
        Ticket.objects.create(event=event, tier=tier, user=buyer, guest_name="Holder")
    if case.startswith("cancelled-ticket"):
        cancelled = Ticket.TicketStatus.CANCELLED
        Ticket.objects.create(event=event, tier=tier, user=buyer, guest_name="Holder", status=cancelled)
    if case == "event-limit-reached" or case.endswith("within-the-limits"):
        _move(event, max_tickets_per_user=1)
    if case == "tier-limit-reached" or case.endswith("within-the-limits"):
        TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=1)
    offer_states: dict[str, dict[str, t.Any]] = {
        "expired": {"expires_at": timezone.now() - timedelta(minutes=1)},
        "revoked": {"status": WaitlistOffer.WaitlistOfferStatus.REVOKED},
        "cutoff": {"is_cutoff_batch": True},
    }
    _offer(event, buyer, **offer_states.get(case, {}))

    listed = act(buyer, "GET", "tier_list", event_id=event.pk)
    assert listed.status_code == 200, listed.content
    row = listed.json()[0]
    response = _buy_seat(buyer, tier, seats[1]) if seated else buy(buyer, tier, 2 if group else 1)

    assert (row["capacity_waived"], response.status_code == 200) == (sells, sells), response.content


def test_the_limit_of_one_tier_leaves_the_other_tier_to_the_holder_of_an_offer(organizer: Organizer) -> None:
    """The tickets of a tier count against the limit of that tier only."""
    event = _ticketed(organizer, max_attendees=1)
    used, free = organizer.tier(event, name="Used"), organizer.tier(event, name="Free")
    buyer = person("holder")
    Ticket.objects.create(event=event, tier=used, user=buyer, guest_name="Holder")
    TicketTier.objects.filter(event=event).update(max_tickets_per_user=1)
    _offer(event, buyer)

    listed = act(buyer, "GET", "tier_list", event_id=event.pk).json()

    assert {row["name"]: row["capacity_waived"] for row in listed} == {"Used": False, "Free": True}
    assert buy(buyer, used, 1).status_code != 200
    assert_accepted(buy(buyer, free, 1))


def _set_seat_state(
    organizer: Organizer, event: Event, seat: VenueSeat, state: str, *, holder: RevelUser, another: RevelUser
) -> None:
    """Block, close or hold the seat, make it accessible or its sector standing, or move the event."""
    if state == "blocked":
        EventSeatOverride.objects.create(event=event, seat=seat, status=EventSeatOverride.OverrideStatus.KILLED)
    elif state in ("inactive", "accessible"):
        VenueSeat.objects.filter(pk=seat.pk).update(is_active=state != "inactive", is_accessible=state == "accessible")
    elif state == "in-a-sector-that-became-standing":
        VenueSector.objects.filter(pk=seat.sector_id).update(kind=VenueSector.Kind.STANDING)
    elif state.startswith("free-"):
        _move(event, venue_id=None if state == "free-without-an-event-venue" else organizer.hall().venue_id)
    elif state.startswith("held"):
        owner, until = holder if state == "held-by-the-holder" else another, timezone.now() + timedelta(minutes=5)
        SeatHold.objects.create(event=event, seat=seat, user=owner, acquired_at=timezone.now(), expires_at=until)


def _price_one_zone(tier: TicketTier, seat: VenueSeat, place: str) -> str:
    """Give the tier a price for one zone, and put the seat in that zone, in another one or in none."""
    venue = seat.sector.venue
    priced = PriceCategory.objects.create(venue=venue, name="Stalls", color="#aa0000")
    other = PriceCategory.objects.create(venue=venue, name="Balcony", color="#00aa00")
    zone = {"in-a-priced-zone": priced, "in-an-unpriced-zone": other, "in-no-zone": None}[place]
    VenueSeat.objects.filter(pk=seat.pk).update(default_price_category=zone)
    TicketTier.objects.filter(pk=tier.pk).update(category_prices={str(priced.pk): "0"})
    return str(priced.pk)


@pytest.mark.parametrize(
    ("mode", "last_seat", "sells"),
    [
        ("user_choice", "sold", False),
        ("user_choice", "blocked", False),
        ("user_choice", "inactive", False),
        ("user_choice", "held-by-another", False),
        ("user_choice", "held-by-the-holder", True),
        ("user_choice", "in-a-priced-zone", True),
        ("user_choice", "in-an-unpriced-zone", False),
        ("user_choice", "in-no-zone", True),
        ("user_choice", "free-without-an-event-venue", True),
        ("user_choice", "free-in-a-venue-the-event-left", True),
        ("best_available", "free", True),
        ("best_available", "accessible", True),
        ("best_available", "sold", False),
        ("best_available", "blocked", False),
        ("best_available", "held-by-another", False),
        ("best_available", "held-by-the-holder", True),
        ("best_available", "in-a-priced-zone", True),
        ("best_available", "in-an-unpriced-zone", False),
        ("best_available", "in-no-zone", False),
        ("best_available", "free-without-an-event-venue", False),
        ("best_available", "free-in-a-venue-the-event-left", False),
        ("best_available", "in-a-sector-that-became-standing", False),
    ],
)
def test_the_tier_list_and_the_checkout_agree_on_the_last_seat_for_a_person_with_an_offer(
    organizer: Organizer, mode: str, last_seat: str, sells: bool
) -> None:
    """On a full event a tier with seats is marked exactly when the holder can still get a seat of it."""
    hall = organizer.hall(seats=2)
    event = _ticketed(organizer, max_attendees=1, venue_id=hall.venue_id)
    tier = organizer.tier(event, seat_assignment_mode=mode, sector_id=hall.sector_id)
    first, buyer = person("first"), person("holder")
    last = VenueSeat.objects.get(pk=hall.seat_ids[1])
    for seat_id in hall.seat_ids if last_seat == "sold" else hall.seat_ids[:1]:
        Ticket.objects.create(event=event, tier=tier, user=first, guest_name="First", seat_id=seat_id)

    group: dict[str, t.Any] = {"tickets": [{"guest_name": "Holder"}]}
    if mode == "user_choice":
        group["tickets"][0]["seat_id"] = str(last.pk)
    if last_seat == "accessible":
        group["accessible_required"] = True
    _set_seat_state(organizer, event, last, last_seat, holder=buyer, another=first)
    if last_seat.endswith("zone"):
        priced_zone = _price_one_zone(tier, last, last_seat)
        if mode == "best_available":
            group["price_category_id"] = priced_zone
    _offer(event, buyer)

    listed = act(buyer, "GET", "tier_list", event_id=event.pk)
    assert listed.status_code == 200, listed.content
    response = act(buyer, "POST", "multi_tier_checkout", to_cart(tier, group), event_id=event.pk)

    assert (listed.json()[0]["capacity_waived"], response.status_code == 200) == (sells, sells), response.content


# ---- the turn on the waitlist and the free place notice ----


def test_an_unused_offer_goes_to_the_next_person(organizer: Organizer) -> None:
    """The first person lets the offer end. The second person gets the next one."""
    event = organizer.event(max_attendees=1)
    holder, first, second = person("holder"), person("first"), person("second")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    for waiter in (first, second):
        assert_accepted(join_waitlist(waiter, event))
    assert_accepted(rsvp(holder, event, "no"))
    offers = WaitlistOffer.objects.filter(event=event)
    assert offers.get().user == first

    offers.update(expires_at=timezone.now() - timedelta(minutes=1))
    run_job("events.expire_waitlist_offers")

    assert offers.get(status=WaitlistOffer.WaitlistOfferStatus.PENDING).user == second


@pytest.mark.parametrize("limit", ["event_maximum", "venue_capacity"])
def test_the_waitlist_is_told_about_a_free_place(organizer: Organizer, limit: str) -> None:
    """Without a time window, the notice goes out whatever limit made the event full."""
    event = organizer.event(max_attendees=1 if limit == "event_maximum" else 0)
    if limit == "venue_capacity":
        hall = organizer.hall(0)
        Venue.objects.filter(pk=hall.venue_id).update(capacity=1)
        _move(event, venue_id=hall.venue_id)
        event.refresh_from_db()
    holder, waiter = person("holder"), person("waiter")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event, waitlist_time_window=None)
    assert_accepted(join_waitlist(waiter, event))

    assert_accepted(rsvp(holder, event, "no"))

    notices = Notification.objects.filter(user=waiter, notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)
    assert notices.count() == 1


# ---- an offer that ended comes back in its turn ----


def _queue(organizer: Organizer, *names: str, **fields: t.Any) -> tuple[Event, RevelUser, list[RevelUser]]:
    """A full event with one place, its holder, and people on the waitlist in the order of ``names``."""
    event = organizer.event(max_attendees=1, **fields)
    holder = person("holder")
    assert_accepted(rsvp(holder, event))
    organizer.open_waitlist(event)
    waiters = [person(name) for name in names]
    for waiter in waiters:
        assert_accepted(join_waitlist(waiter, event))
    return event, holder, waiters


def _let_the_offer_end(event: Event) -> None:
    pending = WaitlistOffer.objects.filter(event=event, status=WaitlistOffer.WaitlistOfferStatus.PENDING)
    pending.update(expires_at=timezone.now())  # now, so it ends after the offers that ended before it
    run_job("events.expire_waitlist_offers")


@pytest.mark.parametrize("past", [False, True], ids=["running", "past-not-swept"])
@pytest.mark.parametrize("way", ["no", "leave"])
def test_a_person_who_gave_up_an_offer_is_selected_again(organizer: Organizer, way: str, past: bool) -> None:
    """The person joins again and gets an offer after somebody who had none."""
    event, holder, (first, second, third) = _queue(organizer, "first", "second", "third")
    assert_accepted(rsvp(holder, event, "no"))
    assert _offered(event) == {first.pk}
    if past:
        WaitlistOffer.objects.filter(event=event, user=first).update(expires_at=timezone.now() - timedelta(minutes=1))

    if way == "no":
        assert_accepted(rsvp(first, event, "no"))
    else:
        assert_accepted(act(first, "DELETE", "leave_waitlist", event_id=event.pk))
    assert _offered(event) == {second.pk}
    assert_accepted(join_waitlist(first, event))

    _let_the_offer_end(event)
    assert _offered(event) == {third.pk}
    _let_the_offer_end(event)
    assert _offered(event) == {first.pk}


@pytest.mark.parametrize("stop", ["cancel", "close_waitlist", "cancel_occurrence"])
def test_an_offer_ended_by_the_organizer_comes_back_in_its_turn(organizer: Organizer, stop: str) -> None:
    """After the restart the next offer goes to the person without one, then to the former holder."""
    series = organizer.series() if stop == "cancel_occurrence" else None
    fields = {"event_series_id": str(series.pk)} if series else {}
    event, holder, (first, second) = _queue(organizer, "first", "second", **fields)
    assert_accepted(rsvp(holder, event, "no"))
    assert _offered(event) == {first.pk}

    if stop == "close_waitlist":
        organizer.open_waitlist(event, waitlist_open=False)
    elif series:
        date = {"occurrence_date": event.start.isoformat()}
        organizer.do("POST", "cancel_series_occurrence", date, slug=organizer.slug, series_id=series.pk)
    else:
        organizer.set_status(event, "cancelled")
    assert _offered(event) == set()

    if stop == "close_waitlist":
        organizer.open_waitlist(event)
        run_job("events.nudge_open_waitlists")
    else:
        organizer.set_status(event, "open")

    assert _offered(event) == {second.pk}
    _let_the_offer_end(event)
    assert _offered(event) == {first.pk}


@pytest.mark.parametrize("state", ["closed", "draft"])
def test_opening_the_event_makes_the_offer(organizer: Organizer, state: str) -> None:
    """A place that becomes free while the event is not open is offered when it opens."""
    event, holder, (first,) = _queue(organizer, "first")
    organizer.set_status(event, state)
    answer = EventRSVP.objects.get(event=event, user=holder)
    # Staff record the "no": the page of a draft event is hidden from the holder.
    organizer.do("PUT", "update_rsvp", {"status": "no", "note": ""}, event_id=event.pk, rsvp_id=answer.pk)
    run_job("events.nudge_open_waitlists")
    assert not WaitlistOffer.objects.filter(event=event).exists()

    organizer.set_status(event, "open")

    assert _offered(event) == {first.pk}


def test_a_revoked_person_stays_out_and_counts_for_no_position(organizer: Organizer) -> None:
    """The revoke excludes the person. The position counts neither that person nor the holder of an offer."""
    event, holder, (first, second, third) = _queue(organizer, "first", "second", "third")
    assert_accepted(rsvp(holder, event, "no"))
    offer = WaitlistOffer.objects.get(event=event)
    assert status_of(third, event)["waitlist_position"] == 2  # the holder of the offer does not count

    organizer.do("POST", "revoke_waitlist_offer", event_id=event.pk, offer_id=offer.pk)

    assert _offered(event) == {second.pk}
    assert status_of(third, event)["waitlist_position"] == 1
    _let_the_offer_end(event)
    assert _offered(event) == {third.pk}
    _let_the_offer_end(event)
    assert _offered(event) == {second.pk}
    offer.refresh_from_db()
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.REVOKED
