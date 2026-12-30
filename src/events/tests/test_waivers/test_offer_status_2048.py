"""My-status and the checkout agree on the one place of a waitlist offer (#2048)."""

import typing as t
import uuid
from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import act, assert_accepted, buy, status_of
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, EventSeatOverride, Ticket, TicketTier, VenueSector, WaitlistOffer
from events.service import capacity_waiver, ticket_service
from events.tests.cart_helpers import to_cart

pytestmark = pytest.mark.django_db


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


def _sector(organizer: Organizer, venue_id: str, seats: int, **fields: t.Any) -> tuple[str, list[str]]:
    """One more sector of the venue; without seats it is a standing area."""
    payload = {
        "name": f"Sector {uuid.uuid4().hex[:8]}",
        "kind": "seated" if seats else "standing",
        "seats": [
            {"label": f"A{n}", "row_label": "A", "number": n, "adjacency_index": n - 1} for n in range(1, seats + 1)
        ],
        **fields,
    }
    created = organizer.do("POST", "create_venue_sector", payload, slug=organizer.slug, venue_id=venue_id)
    return created["id"], [seat["id"] for seat in created["seats"]]


def _event(organizer: Organizer, **fields: t.Any) -> Event:
    hall = organizer.hall(seats=0)
    defaults = {"requires_ticket": True, "max_tickets_per_user": None, "max_attendees": 1}
    return organizer.event(venue_id=hall.venue_id, **{**defaults, **fields})


def _ticket(event: Event, tier: TicketTier, user: RevelUser, **fields: t.Any) -> Ticket:
    return Ticket.objects.create(event=event, tier=tier, user=user, guest_name="Holder", **fields)


def _block(event: Event, *seat_ids: str) -> None:
    for seat_id in seat_ids:
        EventSeatOverride.objects.create(event=event, seat_id=seat_id, status=EventSeatOverride.OverrideStatus.KILLED)


def _offer(event: Event, user: RevelUser, **fields: t.Any) -> None:
    fields = {"expires_at": timezone.now() + timedelta(days=1), **fields}
    WaitlistOffer.objects.create(event=event, user=user, batch_id=uuid.uuid4(), **fields)


def _make_tier(organizer: Organizer, event: Event, kind: str) -> tuple[TicketTier, list[str]]:
    """A tier of ``kind`` with its seats. A sector of a standing tier in a full sector holds one person."""
    fields: dict[str, t.Any] = {"name": kind}
    seats: list[str] = []
    if kind == "group":
        fields["people_per_ticket"] = 2
    elif kind == "full-sector":
        fields["sector_id"], _ = _sector(organizer, str(event.venue_id), 0, capacity=1)
        fields["venue_id"] = str(event.venue_id)
    elif kind.startswith(("seated", "best")):
        fields["sector_id"], seats = _sector(organizer, str(event.venue_id), 3)
        fields["seat_assignment_mode"] = "best_available" if kind.startswith("best") else "user_choice"
    elif kind == "sold-out":
        fields["total_quantity"] = 1
    return organizer.tier(event, **fields), seats


def _fill(event: Event, tier: TicketTier, seats: list[str], filler: RevelUser) -> None:
    """Somebody takes a place of the tier through the checkout."""
    if seats:
        group: dict[str, t.Any] = {"tickets": [{"guest_name": "First"}]}
        if tier.seat_assignment_mode == "user_choice":
            group["tickets"][0]["seat_id"] = seats[0]
        assert_accepted(act(filler, "POST", "multi_tier_checkout", to_cart(tier, group), event_id=event.pk))
    elif tier.people_per_ticket > 1:
        _ticket(event, tier, filler)  # a group does not fit in the one place of the event
    else:
        assert_accepted(buy(filler, tier))


def _checkout(event: Event, tier: TicketTier, seats: list[str], buyer: RevelUser) -> t.Any:
    if tier.seat_assignment_mode == "user_choice":
        group = {"tickets": [{"guest_name": "Holder", "seat_id": seats[2]}]}
        return act(buyer, "POST", "multi_tier_checkout", to_cart(tier, group), event_id=event.pk)
    return buy(buyer, tier, tier.people_per_ticket)


def _rows(status: dict[str, t.Any]) -> dict[str, tuple[t.Any, bool]]:
    """Remaining and sold out per tier id; empty for an eligibility answer."""
    return {row["tier_id"]: (row["remaining"], row["sold_out"]) for row in status.get("remaining_tickets", [])}


CASES = [
    ("plain", "", True),
    ("group", "", False),
    ("full-sector", "", False),
    ("seated", "", True),
    ("seated-no-seat", "", False),
    ("best", "", True),
    ("sold-out", "", False),
    ("plain", "revoked", False),
    ("plain", "expired", False),
    ("plain", "cutoff", False),
]


@pytest.mark.parametrize(
    ("kind", "state", "holds", "sells"),
    [(kind, state, holds, sells) for kind, state, sells in CASES for holds in ("active", "cancelled")]
    + [("plain", "limit-reached", "active", False)],
)
def test_my_status_and_the_checkout_agree_for_a_person_with_an_offer(
    organizer: Organizer, kind: str, state: str, holds: str, sells: bool
) -> None:
    event = _event(organizer)
    tier, seats = _make_tier(organizer, event, kind)
    _fill(event, tier, seats, person("first"))
    buyer = person("holder")
    taken = {str(pk) for pk in Ticket.objects.filter(event=event, seat__isnull=False).values_list("seat_id", flat=True)}
    held = next((pk for pk in seats[1:] if pk not in taken), None)
    seat: dict[str, t.Any] = {"seat_id": held} if held else {}
    status = Ticket.TicketStatus.ACTIVE if holds == "active" else Ticket.TicketStatus.CANCELLED
    _ticket(event, tier, buyer, status=status, **seat)
    if kind == "seated-no-seat":
        _block(event, *seats[1:])
    if state == "limit-reached":
        TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=1)
    offer_states: dict[str, dict[str, t.Any]] = {
        "revoked": {"status": WaitlistOffer.WaitlistOfferStatus.REVOKED},
        "expired": {"expires_at": timezone.now() - timedelta(minutes=1)},
        "cutoff": {"is_cutoff_batch": True},
    }
    _offer(event, buyer, **offer_states.get(state, {}))

    answer = status_of(buyer, event)
    remaining, sold_out = _rows(answer).get(str(tier.pk), (0, False))
    response = _checkout(event, tier, seats, buyer)

    shown = (remaining is None or remaining > 0) and not sold_out
    assert (shown, response.status_code == 200) == (sells, sells), (answer, response.content)
    assert answer.get("can_purchase_more", False) is sells, answer


def test_one_status_call_shows_the_one_place_only_on_the_tiers_that_sell(organizer: Organizer) -> None:
    event = _event(organizer)
    kinds = ["plain", "group", "full-sector", "seated", "seated-no-seat", "best", "sold-out"]
    tiers = {kind: _make_tier(organizer, event, kind) for kind in kinds}
    buyer = person("holder")
    _ticket(event, tiers["plain"][0], buyer)
    full = tiers["full-sector"][0]
    _ticket(event, full, person("first"), sector_id=full.sector_id)
    TicketTier.objects.filter(pk=tiers["sold-out"][0].pk).update(quantity_sold=1)
    _block(event, *tiers["seated-no-seat"][1])
    _offer(event, buyer)

    rows = _rows(status_of(buyer, event))

    shown = {kind: rows[str(tier.pk)][0] for kind, (tier, _) in tiers.items()}
    assert shown == {kind: int(kind in ("plain", "seated", "best")) for kind in kinds}


def test_a_best_available_sector_that_became_standing_is_not_offered(organizer: Organizer) -> None:
    event = _event(organizer)
    tier, seats = _make_tier(organizer, event, "best")
    _fill(event, tier, seats, person("first"))
    buyer = person("holder")
    _ticket(event, tier, buyer, status=Ticket.TicketStatus.CANCELLED, seat_id=seats[1])
    assert tier.sector_id
    VenueSector.objects.filter(pk=tier.sector_id).update(kind=VenueSector.Kind.STANDING)
    _offer(event, buyer)

    listed = act(buyer, "GET", "tier_list", event_id=event.pk).json()
    answer = status_of(buyer, event)

    assert listed[0]["capacity_waived"] is False
    assert _rows(answer).get(str(tier.pk), (0, False))[0] == 0, answer
    assert _checkout(event, tier, seats, buyer).status_code != 200


# ---- people without an offer, and the number of queries ----


def _seated_event(organizer: Organizer, tiers: int, *, max_attendees: int) -> tuple[Event, RevelUser]:
    """An event with seated tiers, each in its own sector; the returned person holds one ticket."""
    event = _event(organizer, max_attendees=max_attendees)
    made = [_make_tier(organizer, event, f"{'best' if n % 2 else 'seated'}-{n}") for n in range(tiers)]
    holder = person("holder")
    _ticket(event, made[0][0], holder, seat_id=made[0][1][0])
    return event, holder


def _queries(event: Event, user: RevelUser) -> int:
    fresh_event = Event.objects.get(pk=event.pk)
    fresh_user = RevelUser.objects.get(pk=user.pk)
    with CaptureQueriesContext(connection) as captured:
        ticket_service.get_user_event_status(fresh_event, fresh_user)
    return len(captured)


@pytest.mark.parametrize(("max_attendees", "free"), [(1, 0), (5, 3)], ids=["full", "room"])
def test_without_an_offer_the_counts_are_the_free_places(organizer: Organizer, max_attendees: int, free: int) -> None:
    event = _event(organizer, max_attendees=max_attendees)
    tier, _ = _make_tier(organizer, event, "plain")
    holder = person("holder")
    _ticket(event, tier, holder)
    if free:
        _ticket(event, tier, person("first"))

    answer = status_of(holder, event)

    assert _rows(answer) == {str(tier.pk): (free, False)}
    assert answer["can_purchase_more"] is bool(free)


def test_an_offer_does_not_limit_the_counts_while_others_can_buy(organizer: Organizer) -> None:
    """Five places, two sold, one kept by the offer: the person can take all three, the group too."""
    event = _event(organizer, max_attendees=5)
    plain, group = _make_tier(organizer, event, "plain")[0], _make_tier(organizer, event, "group")[0]
    holder = person("holder")
    _ticket(event, plain, holder)
    _ticket(event, plain, person("first"))
    _offer(event, holder)

    rows = _rows(status_of(holder, event))

    assert rows == {str(plain.pk): (3, False), str(group.pk): (3, False)}


@pytest.mark.parametrize("max_attendees", [1, 20], ids=["full", "room"])
def test_query_count_without_an_offer(organizer: Organizer, max_attendees: int) -> None:
    counts = {
        number: _queries(*_seated_event(organizer, number, max_attendees=max_attendees)) for number in (1, 2, 5, 6)
    }
    assert len(set(counts.values())) == 1, counts


def test_without_an_offer_the_offer_tiers_are_not_computed(organizer: Organizer) -> None:
    event, holder = _seated_event(organizer, 2, max_attendees=1)

    with patch.object(capacity_waiver, "offer_tier_ids") as offer_tier_ids:
        status_of(holder, event)

    offer_tier_ids.assert_not_called()


def test_the_queries_of_an_offer_do_not_grow_with_the_seated_tiers(organizer: Organizer) -> None:
    counts: dict[tuple[bool, int], int] = {}
    for offered in (False, True):
        for number in (2, 6):
            event, holder = _seated_event(organizer, number, max_attendees=1)
            if offered:
                _offer(event, holder)
            counts[offered, number] = _queries(event, holder)
    assert counts[True, 6] - counts[True, 2] <= counts[False, 6] - counts[False, 2], counts
