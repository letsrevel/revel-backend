"""The one ticket over a limit: an invitation with ``overrides_max_attendees``, and a waitlist offer.

The rules are in ``events.service.capacity_waiver``.
"""

import concurrent.futures
import threading
import time
import typing as t
import uuid
from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_refused,
    buy,
    buy_pass,
    confirm_from_email,
    guest_buy,
    join_waitlist,
    places,
    status_of,
)
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, Ticket, TicketTier, WaitlistOffer
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService
from events.service.event_manager import EligibilityService
from events.service.seating import box_office
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db

SOLD_OUT = "This event is sold out."
TIER_SOLD_OUT = "This ticket tier is sold out."


@pytest.fixture(autouse=True)
def no_pdf() -> Iterator[None]:
    """Ticket mails render a PDF; no rule here is about it."""
    with patch("weasyprint.HTML") as html:
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield


@pytest.fixture
def organizer(db: None) -> Organizer:
    """The owner of a public organization."""
    send_mail_to_real_addresses()
    return Organizer()


def _event(organizer: Organizer, **fields: t.Any) -> Event:
    return organizer.event(requires_ticket=True, **{"max_tickets_per_user": None, **fields})


def _invited(organizer: Organizer, event: Event, name: str = "ivy") -> RevelUser:
    user = person(name)
    organizer.invite(event, user.email, overrides_max_attendees=True)
    return user


def _take(tier: TicketTier, name: str = "first") -> RevelUser:
    user = person(name)
    assert_accepted(buy(user, tier))
    return user


def _full(organizer: Organizer, *, event_fields: dict[str, t.Any] | None = None, **tier: t.Any) -> TicketTier:
    """A tier of an event with one place, which somebody has."""
    event = _event(organizer, **{"max_attendees": 1, **(event_fields or {})})
    created = organizer.tier(event, **tier)
    _take(created)
    return created


def _detail(response: t.Any, status: int, detail: str) -> None:
    assert (response.status_code, response.json()["detail"]) == (status, detail), response.content


def _cart(buyer: RevelUser, event: Event, *tiers: TicketTier) -> t.Any:
    items = [{"tier_id": str(tier.pk), "tickets": [{"guest_name": "Holder"}]} for tier in tiers]
    return act(buyer, "POST", "multi_tier_checkout", {"items": items}, event_id=event.pk)


def _listed(viewer: RevelUser | None, event: Event, *, link: str | None = None) -> dict[str, tuple[bool, t.Any]]:
    response = act(viewer, "GET", "tier_list", link=link, event_id=event.pk)
    assert response.status_code == 200, response.content
    return {row["name"]: (row["capacity_waived"], row["total_available"]) for row in response.json()}


def _one_more(tier_id: t.Any) -> list[dict[str, t.Any]]:
    return [{"tier_id": str(tier_id), "remaining": 1, "sold_out": False, "can_purchase": True}]


def _offer(event: Event, user: RevelUser, **fields: t.Any) -> WaitlistOffer:
    return WaitlistOffer.objects.create(
        event=event, user=user, expires_at=timezone.now() + timedelta(days=1), batch_id=uuid.uuid4(), **fields
    )


# ---- the checkout ----


def test_the_venue_capacity_is_an_event_maximum_too(organizer: Organizer) -> None:
    hall = organizer.hall(seats=0)
    organizer.do("PUT", "update_organization_venue", {"capacity": 1}, slug=organizer.slug, venue_id=hall.venue_id)
    tier = _full(organizer, event_fields={"max_attendees": 0, "venue_id": hall.venue_id})
    buyer = _invited(organizer, tier.event)

    assert_accepted(buy(buyer, tier))
    assert places(buyer, tier.event) == (1, 0)


def test_tier_and_event_full_together_and_the_sale_is_counted(organizer: Organizer) -> None:
    tier = _full(organizer, total_quantity=1)
    buyer = _invited(organizer, tier.event)

    assert_accepted(buy(buyer, tier))

    tier.refresh_from_db()
    assert (tier.quantity_sold, tier.total_quantity) == (2, 1)
    assert _listed(person("ben"), tier.event) == {"Entry": (False, 0)}
    admin = organizer.do("GET", "list_ticket_tiers", event_id=tier.event_id)
    assert [row["total_available"] for row in admin["results"]] == [0]


def test_a_second_ticket_waits_for_the_first_to_be_cancelled(organizer: Organizer) -> None:
    tier = _full(organizer)
    buyer = _invited(organizer, tier.event)
    assert_accepted(buy(buyer, tier))

    assert_refused(buy(buyer, tier), "event_is_full")

    Ticket.objects.filter(event=tier.event_id, user=buyer).update(status=Ticket.TicketStatus.CANCELLED)
    assert_accepted(buy(buyer, tier))
    assert places(buyer, tier.event) == (1, 0)


def test_a_group_ticket_is_not_covered(organizer: Organizer) -> None:
    event = _event(organizer)
    tier = organizer.tier(event, total_quantity=2, people_per_ticket=2)
    assert_accepted(buy(person("first"), tier, 2))
    buyer = _invited(organizer, event)

    _detail(buy(buyer, tier, 2), 429, TIER_SOLD_OUT)
    assert _listed(buyer, event) == {"Entry": (False, 0)}


def test_a_cart_of_two_on_a_sold_out_tier_is_refused(organizer: Organizer) -> None:
    event = _event(organizer)
    tier = organizer.tier(event, total_quantity=1)
    _take(tier)
    buyer = _invited(organizer, event)

    _detail(buy(buyer, tier, 2), 429, TIER_SOLD_OUT)


def test_a_cart_of_two_tiers_is_refused(organizer: Organizer) -> None:
    event = _event(organizer)
    first, second = organizer.tier(event, total_quantity=1), organizer.tier(event, name="Other", total_quantity=1)
    _take(first)
    _take(second, "second")
    buyer = _invited(organizer, event)

    _detail(_cart(buyer, event, first, second), 429, TIER_SOLD_OUT)
    assert places(buyer, event) == (0, 0)


def test_the_status_of_a_cancelled_holder_offers_the_one_ticket(organizer: Organizer) -> None:
    tier = _full(organizer, total_quantity=1)
    buyer = _invited(organizer, tier.event)
    assert_accepted(buy(buyer, tier))
    Ticket.objects.filter(event=tier.event_id, user=buyer).update(status=Ticket.TicketStatus.CANCELLED)

    status = status_of(buyer, tier.event)

    assert status["can_purchase_more"] is True
    assert status["remaining_tickets"] == _one_more(tier.pk)


def test_a_sold_out_tier_of_an_event_with_room_is_offered_once(organizer: Organizer) -> None:
    event = _event(organizer, max_attendees=10)
    tier = organizer.tier(event, total_quantity=1)
    _take(tier)
    buyer = _invited(organizer, event)
    ticket = Ticket.objects.create(
        event=event, tier=tier, user=buyer, guest_name="Holder", status=Ticket.TicketStatus.CANCELLED
    )

    status = status_of(buyer, event)

    assert status["remaining_tickets"] == _one_more(ticket.tier_id)


@pytest.mark.parametrize("limited", ["event", "tier"])
def test_a_personal_limit_of_zero_leaves_no_extra_ticket(organizer: Organizer, limited: str) -> None:
    """The checkout refuses the ticket, so the list and the status do not offer it."""
    tier = _full(organizer)
    TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=0 if limited == "tier" else None)
    Event.objects.filter(pk=tier.event_id).update(max_tickets_per_user=0 if limited == "event" else None)
    buyer = _invited(organizer, tier.event)

    assert _listed(buyer, tier.event) == {"Entry": (False, 0)}
    assert status_of(buyer, tier.event)["allowed"] is False
    assert buy(buyer, tier).status_code != 200


def test_a_sector_that_changed_before_the_lock_is_checked(organizer: Organizer) -> None:
    """The ticket goes to the sector of the locked tier, so that sector must have room."""
    hall = organizer.hall(seats=0, capacity=1)
    event = _event(organizer, venue_id=hall.venue_id)
    full = organizer.tier(event, name="Full", venue_id=hall.venue_id, sector_id=hall.sector_id)
    moved = organizer.tier(event, name="Moved")
    _take(full)
    as_read = TicketTier.objects.get(pk=moved.pk)
    TicketTier.objects.filter(pk=moved.pk).update(venue_id=hall.venue_id, sector_id=hall.sector_id)

    with pytest.raises(HttpError) as refusal:
        BatchTicketService(event, as_read, person("ben")).create_batch(items=[TicketPurchaseItem(guest_name="Holder")])

    assert (refusal.value.status_code, str(refusal.value)) == (429, "This sector is full.")


def test_a_full_sector_is_not_waived(organizer: Organizer) -> None:
    hall = organizer.hall(seats=0, capacity=1)
    tier = _full(
        organizer,
        event_fields={"venue_id": hall.venue_id},
        venue_id=hall.venue_id,
        sector_id=hall.sector_id,
    )
    buyer = _invited(organizer, tier.event)

    assert_refused(buy(buyer, tier), "event_is_full")
    assert status_of(buyer, tier.event)["reason_code"] == "event_is_full"
    assert _listed(buyer, tier.event) == {"Entry": (False, 0)}


def test_a_mixed_event_sells_only_the_unseated_ticket(organizer: Organizer) -> None:
    hall = organizer.hall()
    event = _event(organizer, max_attendees=1, venue_id=hall.venue_id)
    seated = organizer.tier(event, name="Seat", seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    standing = organizer.tier(event, name="Standing")
    _take(standing)
    buyer = _invited(organizer, event)

    assert status_of(buyer, event)["allowed"] is True
    seat = {"tickets": [{"guest_name": "Holder", "seat_id": hall.seat_ids[0]}]}
    _detail(act(buyer, "POST", "multi_tier_checkout", to_cart(seated, seat), event_id=event.pk), 429, SOLD_OUT)
    assert _listed(buyer, event) == {"Seat": (False, 0), "Standing": (True, 0)}
    assert_accepted(buy(buyer, standing))


@pytest.mark.parametrize(
    "tier_fields", [{"sales_paused": True}, {"purchasable_by": "members"}], ids=["paused", "other"]
)
def test_without_a_tier_to_buy_the_invitee_reads_full_and_joins_the_waitlist(
    organizer: Organizer, tier_fields: dict[str, t.Any]
) -> None:
    hall = organizer.hall()
    event = _event(organizer, max_attendees=1, venue_id=hall.venue_id, waitlist_open=True)
    organizer.tier(event, name="Seat", seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    standing = organizer.tier(event, name="Standing")
    _take(standing)
    TicketTier.objects.filter(pk=standing.pk).update(**tier_fields)
    buyer = _invited(organizer, event)

    status = status_of(buyer, event)

    assert (status["allowed"], status["reason_code"], status["next_step"]) == (False, "event_is_full", "join_waitlist")
    assert_accepted(join_waitlist(buyer, event))


def test_the_door_sale_gets_no_extra_ticket(organizer: Organizer) -> None:
    """A control: the box office sells seats only, and calls the capacity checks directly."""
    hall = organizer.hall()
    event = _event(organizer, max_attendees=1, venue_id=hall.venue_id)
    seated = organizer.tier(event, seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    standing = organizer.tier(event, name="Standing")
    _take(standing)
    buyer = _invited(organizer, event)

    with pytest.raises(HttpError) as refusal:
        box_office.sell(
            event,
            tier=seated,
            seat_id=uuid.UUID(hall.seat_ids[0]),
            payment_method=TicketTier.PaymentMethod.AT_THE_DOOR,
            recipient=buyer,
            guest_name="Holder",
        )

    assert str(refusal.value) == SOLD_OUT


def test_the_series_pass_gets_no_extra_ticket(organizer: Organizer) -> None:
    """A control: a series pass counts the event maximum for everybody."""
    series = organizer.series()
    event = _event(organizer, max_attendees=1, event_series_id=str(series.pk))
    tier = organizer.tier(event)
    series_pass = organizer.series_pass(series, [tier])
    _take(tier)
    buyer = _invited(organizer, event)

    response = buy_pass(buyer, series_pass)

    assert response.status_code in (400, 409, 429), response.content
    assert places(buyer, event) == (0, 0)


# ---- guests ----


def test_the_first_answer_to_a_guest_does_not_depend_on_held_tickets(organizer: Organizer) -> None:
    event = _event(organizer, max_attendees=1, can_attend_without_login=True)
    tier = organizer.tier(event)
    link = organizer.link(event, uses=5, overrides_max_attendees=True)
    holder = RevelUser.objects.create_user(username="holder@example.com", email="holder@example.com", guest=True)
    Ticket.objects.create(event=event, tier=tier, user=holder, guest_name="Holder", status=Ticket.TicketStatus.ACTIVE)

    with_ticket = guest_buy("holder@example.com", tier, link=link)
    without = guest_buy("fresh@example.com", tier, link=link)

    assert (with_ticket.status_code, with_ticket.json()) == (without.status_code, without.json())
    assert without.status_code == 200, without.content

    _detail(confirm_from_email("holder@example.com"), 429, SOLD_OUT)
    assert_accepted(confirm_from_email("fresh@example.com"))
    assert places("fresh@example.com", event) == (1, 0)


# ---- the waitlist offer ----


def _offered_then_overtaken(organizer: Organizer, **offer: t.Any) -> tuple[TicketTier, RevelUser]:
    """Two places: one sold, one offered to ben; then an invitee buys over the maximum."""
    event = _event(organizer, max_attendees=2, waitlist_open=True)
    tier = organizer.tier(event)
    _take(tier)
    ben = person("ben")
    _offer(event, ben, **offer)
    assert_accepted(buy(_invited(organizer, event), tier))
    return tier, ben


def test_the_holder_of_an_offer_keeps_one_place(organizer: Organizer) -> None:
    tier, ben = _offered_then_overtaken(organizer)

    assert status_of(ben, tier.event)["allowed"] is True
    _detail(buy(ben, tier, 2), 429, SOLD_OUT)
    assert_accepted(buy(ben, tier))
    assert places(ben, tier.event) == (1, 0)
    assert_refused(buy(ben, tier), "event_is_full", "join_waitlist")


def test_the_status_of_an_offer_holder_with_a_cancelled_ticket(organizer: Organizer) -> None:
    tier, ben = _offered_then_overtaken(organizer)
    Ticket.objects.create(
        event=tier.event, tier=tier, user=ben, guest_name="Holder", status=Ticket.TicketStatus.CANCELLED
    )

    status = status_of(ben, tier.event)

    assert status["can_purchase_more"] is True
    assert status["remaining_tickets"] == _one_more(tier.pk)


def test_the_status_counts_the_offers_of_others(organizer: Organizer) -> None:
    """Two places are free, both offered to others: the invitee gets one ticket, as the checkout says."""
    event = _event(organizer, max_attendees=10, waitlist_open=True)
    tier = organizer.tier(event)
    first = person("first")
    for _ in range(8):
        Ticket.objects.create(
            event=event, tier=tier, user=first, guest_name="Holder", status=Ticket.TicketStatus.ACTIVE
        )
    _offer(event, person("ben"))
    _offer(event, person("cleo"))
    buyer = _invited(organizer, event)
    Ticket.objects.create(event=event, tier=tier, user=buyer, guest_name="Holder", status=Ticket.TicketStatus.CANCELLED)

    status = status_of(buyer, event)

    assert status["can_purchase_more"] is True
    assert status["remaining_tickets"] == _one_more(tier.pk)
    _detail(buy(buyer, tier, 2), 429, SOLD_OUT)
    assert_accepted(buy(buyer, tier))


def test_the_status_of_a_ticket_holder_counts_the_offers_of_others(organizer: Organizer) -> None:
    """Without a waiver too: the free place is kept for the person with the offer."""
    event = _event(organizer, max_attendees=2, waitlist_open=True)
    tier = organizer.tier(event)
    holder = _take(tier)
    _offer(event, person("ben"))

    status = status_of(holder, event)

    assert (status["can_purchase_more"], status["remaining_tickets"][0]["remaining"]) == (False, 0)
    assert buy(holder, tier).status_code != 200


def test_a_cutoff_offer_keeps_no_place(organizer: Organizer) -> None:
    """A control: cutoff offers race for the free places."""
    event = _event(organizer, max_attendees=1, waitlist_open=True)
    tier = organizer.tier(event)
    _take(tier)
    ben = person("ben")
    _offer(event, ben, is_cutoff_batch=True)

    assert EligibilityService(ben, event).check_eligibility().allowed is False


def test_the_invitation_counts_for_its_own_event_only(organizer: Organizer) -> None:
    buyer = _invited(organizer, _event(organizer))
    event = _event(organizer, max_attendees=5)
    tier = organizer.tier(event, total_quantity=1)
    _take(tier)

    _detail(buy(buyer, tier), 429, TIER_SOLD_OUT)
    assert _listed(buyer, event) == {"Entry": (False, 0)}


# ---- the public list ----


def test_the_list_marks_what_the_invitee_can_still_buy(organizer: Organizer) -> None:
    event = _event(organizer, max_attendees=2)
    tier = organizer.tier(event, total_quantity=1)
    organizer.tier(event, name="Other")
    buyer = _invited(organizer, event)
    assert _listed(buyer, event) == {"Entry": (False, 1), "Other": (False, 2)}

    _take(tier)
    assert _listed(buyer, event) == {"Entry": (True, 0), "Other": (False, 1)}
    assert _listed(person("ben"), event) == {"Entry": (False, 0), "Other": (False, 1)}

    _take(tier=TicketTier.objects.get(event=event, name="Other"), name="second")
    assert _listed(buyer, event) == {"Entry": (True, 0), "Other": (True, 0)}

    assert_accepted(buy(buyer, tier))
    assert _listed(buyer, event) == {"Entry": (False, 0), "Other": (False, 0)}


@pytest.mark.parametrize("waives", [True, False], ids=["waiving-link", "plain-link"])
def test_the_list_marks_it_for_a_visitor_with_a_link(organizer: Organizer, waives: bool) -> None:
    tier = _full(organizer, event_fields={"can_attend_without_login": True})
    link = organizer.link(tier.event, overrides_max_attendees=waives)

    assert _listed(None, tier.event, link=link) == {"Entry": (waives, 0)}
    assert _listed(None, tier.event) == {"Entry": (False, 0)}


# ---- two checkouts at once ----


def _race(event: Event, carts: list[tuple[RevelUser, TicketTier]]) -> list[bool]:
    """Check out every cart at the same moment; True where the checkout went through."""
    barrier = threading.Barrier(len(carts))

    def run(user_id: t.Any, tier_id: t.Any) -> bool:
        try:
            service = BatchTicketService(
                Event.objects.get(pk=event.pk),
                TicketTier.objects.get(pk=tier_id),
                RevelUser.objects.get(pk=user_id),
            )
            barrier.wait(timeout=10)
            service.create_batch(items=[TicketPurchaseItem(guest_name="Holder")])
            return True
        except HttpError as error:
            assert error.status_code == 429, error
            return False
        finally:
            connection.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(carts)) as pool:
        return list(pool.map(run, *zip(*[(user.pk, tier.pk) for user, tier in carts])))


def _race_event(organizer: Organizer, *, places_: int, sold: int) -> tuple[Event, TicketTier, TicketTier]:
    event = _event(organizer, max_attendees=places_)
    first, second = organizer.tier(event), organizer.tier(event, name="Other")
    for number in range(sold):
        _take(first, f"sold{number}")
    return event, first, second


@pytest.mark.django_db(transaction=True)
def test_two_carts_of_one_invitee_give_one_ticket_over_the_maximum(organizer: Organizer) -> None:
    """Real transactions: two threads must see the row locks of each other. Two tiers, so only the Event lock."""
    event, first, second = _race_event(organizer, places_=1, sold=1)
    buyer = _invited(organizer, event)

    results = _race(event, [(buyer, first), (buyer, second)])

    assert sorted(results) == [False, True]
    assert Ticket.objects.filter(event=event).count() == 2


def _wait_for_a_blocked_checkout() -> None:
    """Return when another session waits for a row lock."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")  # the view is cached for the whole transaction
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.02)  # a poll interval; the condition above is the proof
    raise AssertionError("The second checkout never waited for the first.")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("invitee_first", [True, False])
def test_the_last_place_goes_to_the_first_cart_and_the_waiver_adds_one(
    organizer: Organizer, invitee_first: bool
) -> None:
    """Real transactions: the second cart starts while the first one holds the event lock.

    The invitee always gets a ticket. The other buyer gets one only when they come first.
    """
    event, invitee_tier, other_tier = _race_event(organizer, places_=2, sold=1)
    invitee, ben = _invited(organizer, event), person("ben")
    carts = [(invitee, invitee_tier), (ben, other_tier)]
    first, second = carts if invitee_first else reversed(carts)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            BatchTicketService(event, first[1], first[0]).create_batch(items=[TicketPurchaseItem(guest_name="Holder")])
            waiting = pool.submit(_race, event, [second])
            _wait_for_a_blocked_checkout()
        second_bought = waiting.result(timeout=30)

    assert second_bought == [not invitee_first]
    assert Ticket.objects.filter(event=event).count() == (2 if invitee_first else 3)
    assert Ticket.objects.filter(event=event, user=invitee).count() == 1
