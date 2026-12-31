"""The buyer's note (#2116) and the guest's pronouns (#2117), through every checkout path."""

import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import jwt
import pytest
from django.conf import settings
from django.core import mail
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.jwt import create_token
from accounts.models import RevelUser
from common.keys import signing_key
from events import schema
from events.models import (
    Event,
    EventRSVP,
    Ticket,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WaitlistOffer,
)
from events.service import guest_pronouns, guest_tokens, ticket_guest_name_service
from events.service.batch_ticket_service import CartGroup
from events.tasks import send_guest_ticket_confirmation

pytestmark = pytest.mark.django_db

NOTE = "Привет, we need 2 chairs 🪑"
TYPED = "they/them"
EMAIL = "new.guest@example.com"


@pytest.fixture
def notes_event(guest_event_with_tickets: Event) -> Event:
    """A ticketed event that takes notes, needs no ticket names and sells a person several tickets."""
    guest_event_with_tickets.accept_rsvp_notes = True
    guest_event_with_tickets.require_ticket_names = False
    guest_event_with_tickets.max_tickets_per_user = 50
    guest_event_with_tickets.save()
    return guest_event_with_tickets


@pytest.fixture
def tiers(
    notes_event: Event,
    free_tier: TicketTier,
    offline_tier: TicketTier,
    online_tier: TicketTier,
    pwyc_tier: TicketTier,
    pwyc_online_tier: TicketTier,
) -> dict[str, TicketTier]:
    """One tier for each way to pay, and a seated one."""
    venue = Venue.objects.create(organization=notes_event.organization, name="Hall", capacity=10)
    sector = VenueSector.objects.create(venue=venue, name="Stalls", capacity=10)
    VenueSeat.objects.create(sector=sector, label="A1", row_label="A", number="1", adjacency_index=0)
    door = TicketTier.objects.create(
        event=notes_event, name="Door", price=Decimal("8"), payment_method=TicketTier.PaymentMethod.AT_THE_DOOR
    )
    seated = TicketTier.objects.create(
        event=notes_event,
        name="Seated",
        price=Decimal("0"),
        payment_method=TicketTier.PaymentMethod.FREE,
        venue=venue,
        sector=sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
    )
    return {
        "free": free_tier,
        "offline": offline_tier,
        "door": door,
        "online": online_tier,
        "pwyc": pwyc_tier,
        "pwyc_online": pwyc_online_tier,
        "seated": seated,
    }


def _items(tiers: dict[str, TicketTier], way: str) -> list[dict[str, t.Any]]:
    """A cart of two tickets; one for the seat, and two tiers for ``mixed``."""
    if way == "mixed":
        return [
            {"tier_id": str(tiers["free"].pk), "tickets": [{}, {}]},
            {"tier_id": str(tiers["seated"].pk), "tickets": [{"seat_id": str(VenueSeat.objects.get().pk)}]},
        ]
    item: dict[str, t.Any] = {"tier_id": str(tiers[way].pk), "tickets": [{}, {}]}
    if way == "seated":
        item["tickets"] = [{"seat_id": str(VenueSeat.objects.get().pk)}]
    if way.startswith("pwyc"):
        item["pwyc_amount"] = "12.00"
    return [item]


def _post(name: str, body: dict[str, t.Any], client: Client | None = None, **kwargs: t.Any) -> t.Any:
    return (client or Client()).post(reverse(f"api:{name}", kwargs=kwargs), data=body, content_type="application/json")


def _guest_checkout(
    event: Event, items: list[dict[str, t.Any]], capture: DjangoCaptureOnCommitCallbacks, **body: t.Any
) -> tuple[t.Any, str | None]:
    """Post the guest cart; return the response and the token of the email, if one goes out."""
    with patch("events.tasks.send_guest_ticket_confirmation.delay") as send, capture(execute=True):
        response = _post(
            "guest_multi_tier_checkout",
            {"email": EMAIL, "first_name": "Ana", "last_name": "Rossi", "items": items, **body},
            event_id=event.pk,
        )
    return response, send.call_args.args[1] if send.called else None


WAYS = ["free", "offline", "door", "online", "pwyc", "pwyc_online", "seated", "mixed"]


@pytest.mark.parametrize("way", WAYS)
def test_signed_in_buyer_note_is_on_every_ticket(
    notes_event: Event, tiers: dict[str, TicketTier], member_client: Client, member_user: RevelUser, way: str
) -> None:
    items = _items(tiers, way)

    response = _post(
        "multi_tier_checkout", {"items": items, "note": f" {NOTE} "}, member_client, event_id=notes_event.pk
    )

    assert response.status_code == 200, response.content
    tickets = list(Ticket.objects.filter(user=member_user))
    assert len(tickets) == sum(len(item["tickets"]) for item in items)
    assert {(ticket.note, ticket.guest_pronouns) for ticket in tickets} == {(NOTE, "")}


@pytest.mark.parametrize("way", WAYS)
def test_guest_note_is_on_every_ticket_and_the_pronouns_on_one(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    way: str,
) -> None:
    items = _items(tiers, way)

    response, token = _guest_checkout(notes_event, items, django_capture_on_commit_callbacks, note=NOTE, pronouns=TYPED)

    assert response.status_code == 200, response.content
    assert (token is None) is ("online" in way)
    if token:
        assert not Ticket.objects.exists()
        confirmed = _post("confirm_guest_action", {"token": token})
        assert confirmed.status_code == 200, confirmed.content
    tickets = list(Ticket.objects.all())
    assert len(tickets) == sum(len(item["tickets"]) for item in items)
    assert {ticket.note for ticket in tickets} == {NOTE}
    assert sorted(ticket.guest_pronouns for ticket in tickets) == [""] * (len(tickets) - 1) + [TYPED]
    assert RevelUser.objects.get(email=EMAIL).pronouns == TYPED


@pytest.mark.parametrize("way", ["free", "online"])
def test_guest_pronouns_go_on_the_ticket_with_the_typed_name(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    way: str,
) -> None:
    items = [{"tier_id": str(tiers[way].pk), "tickets": [{"guest_name": "Bo"}, {"guest_name": "Ana Rossi"}]}]

    response, token = _guest_checkout(notes_event, items, django_capture_on_commit_callbacks, pronouns=TYPED)
    if token:
        response = _post("confirm_guest_action", {"token": token})

    assert response.status_code == 200, response.content
    assert dict(Ticket.objects.values_list("guest_name", "guest_pronouns")) == {"Bo": "", "Ana Rossi": TYPED}


def test_waitlist_offer_keeps_the_note(
    notes_event: Event, tiers: dict[str, TicketTier], member_client: Client, member_user: RevelUser
) -> None:
    Event.objects.filter(pk=notes_event.pk).update(max_attendees=1, waitlist_open=True)
    offer = WaitlistOffer.objects.create(
        event=notes_event, user=member_user, expires_at=timezone.now() + timedelta(hours=1), batch_id=uuid.uuid4()
    )
    items = [{"tier_id": str(tiers["free"].pk), "tickets": [{}]}]

    response = _post("multi_tier_checkout", {"items": items, "note": NOTE}, member_client, event_id=notes_event.pk)

    assert response.status_code == 200, response.content
    offer.refresh_from_db()
    assert offer.status == WaitlistOffer.WaitlistOfferStatus.CLAIMED
    assert Ticket.objects.get().note == NOTE


# ---- the switch ----


@pytest.mark.parametrize("way", ["free", "online"])
def test_note_is_refused_when_the_event_takes_none(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    member_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    way: str,
) -> None:
    Event.objects.filter(pk=notes_event.pk).update(accept_rsvp_notes=False)
    items = _items(tiers, way)

    member = _post("multi_tier_checkout", {"items": items, "note": NOTE}, member_client, event_id=notes_event.pk)
    guest, token = _guest_checkout(notes_event, items, django_capture_on_commit_callbacks, note=NOTE)

    for response in (member, guest):
        assert response.status_code == 400
        assert response.json()["detail"] == "This event does not accept notes."
    assert token is None
    assert not Ticket.objects.exists()
    assert not RevelUser.objects.filter(email=EMAIL).exists()
    blank = _post("multi_tier_checkout", {"items": items, "note": "  "}, member_client, event_id=notes_event.pk)
    assert blank.status_code == 200, blank.content


def test_note_is_dropped_when_notes_are_switched_off_before_the_click(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    _, token = _guest_checkout(
        notes_event, _items(tiers, "free"), django_capture_on_commit_callbacks, note=NOTE, pronouns=TYPED
    )
    Event.objects.filter(pk=notes_event.pk).update(accept_rsvp_notes=False)

    response = _post("confirm_guest_action", {"token": token})

    assert response.status_code == 200, response.content
    assert {ticket.note for ticket in Ticket.objects.all()} == {""}
    assert Ticket.objects.filter(guest_pronouns=TYPED).count() == 1


@pytest.mark.parametrize("field", ["note", "pronouns", "first_name", "last_name"])
def test_a_nul_character_is_refused_before_a_write(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    field: str,
) -> None:
    """PostgreSQL cannot store the character, so without the check the insert fails with a 500."""
    items = _items(tiers, "online")

    response, _ = _guest_checkout(notes_event, items, django_capture_on_commit_callbacks, **{field: "a\x00b"})

    assert response.status_code == 422, response.content
    assert not RevelUser.objects.filter(email=EMAIL).exists()


# ---- the guest account ----


@pytest.mark.parametrize("stored", ["she/her", ""])
def test_existing_guest_never_changes(
    notes_event: Event,
    guest_event: Event,
    tiers: dict[str, TicketTier],
    existing_guest_user: RevelUser,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    stored: str,
) -> None:
    RevelUser.objects.filter(pk=existing_guest_user.pk).update(pronouns=stored)
    email = existing_guest_user.email

    checkout, _ = _guest_checkout(
        notes_event, _items(tiers, "online"), django_capture_on_commit_callbacks, email=email, pronouns=TYPED
    )
    rsvp = _post("guest_rsvp", {"email": email, "pronouns": TYPED}, event_id=guest_event.pk, answer="yes")

    assert (checkout.status_code, rsvp.status_code) == (200, 200)
    existing_guest_user.refresh_from_db()
    assert existing_guest_user.pronouns == stored
    assert Ticket.objects.filter(guest_pronouns=TYPED).count() == 1


def test_guest_rsvp_gives_the_pronouns_to_a_new_guest(guest_event: Event) -> None:
    response = _post("guest_rsvp", {"email": EMAIL, "pronouns": f" {TYPED} "}, event_id=guest_event.pk, answer="yes")

    assert response.status_code == 200, response.content
    assert RevelUser.objects.get(email=EMAIL).pronouns == TYPED
    assert not EventRSVP.objects.exists()


# ---- which ticket is the guest's own ----


@pytest.mark.parametrize(
    ("size", "names", "position"),
    [
        (1, [None, None], 0),
        (1, ["Bo", None], 1),
        (1, ["Bo", "  ana   ROSSI "], 1),
        (1, ["Bo", "Ana"], None),
        (1, ["Bo", "Cleo"], None),
        (2, ["Bo", None, "Ana Rossi", "Dan"], 2),
        (2, ["Bo", None], None),
    ],
)
def test_own_ticket(free_tier: TicketTier, size: int, names: list[str | None], position: int | None) -> None:
    free_tier.people_per_ticket = size
    group = CartGroup(tier=free_tier, items=[schema.TicketPurchaseItem(guest_name=name) for name in names])

    found = guest_pronouns.for_own_ticket([group], TYPED, "Ana Rossi")

    assert found == (None if position is None else (TYPED, free_tier.pk, position))
    assert guest_pronouns.for_own_ticket([group], "", "Ana Rossi") is None


def test_own_ticket_is_never_the_one_of_another_person(free_tier: TicketTier) -> None:
    person = schema.TicketPurchaseItem.model_validate({"day_member": {"full_name": "Bo B", "email": "bo@example.com"}})
    items = [person, schema.TicketPurchaseItem()]

    assert guest_pronouns.for_own_ticket([CartGroup(tier=free_tier, items=items)], TYPED, "") == (
        TYPED,
        free_tier.pk,
        1,
    )


@pytest.mark.parametrize(("name", "kept"), [("ana  rossi", TYPED), ("Bo", ""), ("", "")])
def test_rename_to_another_name_clears_the_pronouns(
    notes_event: Event, free_tier: TicketTier, existing_guest_user: RevelUser, name: str, kept: str
) -> None:
    ticket = Ticket.objects.create(
        event=notes_event,
        tier=free_tier,
        user=existing_guest_user,
        guest_name="Ana Rossi",
        guest_pronouns=TYPED,
        note=NOTE,
    )

    ticket_guest_name_service.update_guest_name(ticket, name)

    ticket.refresh_from_db()
    assert (ticket.guest_name, ticket.guest_pronouns, ticket.note) == (name, kept, NOTE)


def test_rename_to_the_same_name_in_another_unicode_form_keeps_the_pronouns(
    notes_event: Event, free_tier: TicketTier, existing_guest_user: RevelUser
) -> None:
    """The two spellings are canonically equal, but case folding splits them when it comes first."""
    ticket = Ticket.objects.create(
        event=notes_event,
        tier=free_tier,
        user=existing_guest_user,
        guest_name="\u03b1\u0345\u0301",
        guest_pronouns=TYPED,
    )

    ticket_guest_name_service.update_guest_name(ticket, "\u1fb4")

    ticket.refresh_from_db()
    assert ticket.guest_pronouns == TYPED


def test_a_ticket_that_became_a_companion_before_the_click_gets_no_pronouns(
    notes_event: Event, tiers: dict[str, TicketTier], django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks
) -> None:
    """The organizer can change the group size before the first sale, so the position in the link can be old."""
    items = [{"tier_id": str(tiers["free"].pk), "tickets": [{"guest_name": "Bo"}, {}]}]
    _, token = _guest_checkout(notes_event, items, django_capture_on_commit_callbacks, pronouns=TYPED)
    TicketTier.objects.filter(pk=tiers["free"].pk).update(people_per_ticket=2)

    response = _post("confirm_guest_action", {"token": token})

    assert response.status_code == 200, response.content
    assert sorted(Ticket.objects.values_list("guest_name", "guest_pronouns")) == [("", ""), ("Bo", "")]


# ---- the token ----


def _cart(tier: TicketTier, count: int, name: str = "") -> list[dict[str, t.Any]]:
    return [{"tier_id": str(tier.pk), "tickets": [{"guest_name": name} for _ in range(count)]}]


def test_longest_note_fits_the_link_with_a_cart_and_too_large_a_cart_is_refused(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    name = "Александра Иванова"

    def checkout(count: int) -> tuple[t.Any, str | None]:
        return _guest_checkout(
            notes_event,
            _cart(tiers["free"], count, name),
            django_capture_on_commit_callbacks,
            note="😀" * 200,
            pronouns=TYPED,
        )

    fits, token = checkout(10)
    refused, no_token = checkout(50)

    assert fits.status_code == 200 and token is not None and len(token) <= 4096
    assert guest_tokens.validate_and_decode_guest_token(token).note == "😀" * 200
    assert (refused.status_code, refused.json()["code"], no_token) == (400, "guest_cart_too_large", None)


def test_token_of_the_old_encoder_still_confirms(
    notes_event: Event, tiers: dict[str, TicketTier], existing_guest_user: RevelUser
) -> None:
    """A token in flight at the deploy has escaped text and none of the new fields."""
    group = CartGroup(tier=tiers["free"], items=[schema.TicketPurchaseItem(guest_name="Женя")])
    new = guest_tokens.create_guest_ticket_token(existing_guest_user, notes_event.pk, groups=[group])
    claims = jwt.decode(new, options={"verify_signature": False})
    assert not {"note", "pronouns"} & claims.keys()
    old = create_token(claims, signing_key(), settings.JWT_ALGORITHM)
    assert len(old) > len(new)

    response = _post("confirm_guest_action", {"token": old})

    assert response.status_code == 200, response.content
    ticket = Ticket.objects.get()
    assert (ticket.guest_name, ticket.note, ticket.guest_pronouns) == ("Женя", "", "")


def test_link_with_non_ascii_text_survives_the_email(
    notes_event: Event,
    tiers: dict[str, TicketTier],
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    from urllib.parse import parse_qs, quote, urlsplit

    _, token = _guest_checkout(notes_event, _items(tiers, "free"), django_capture_on_commit_callbacks, note=NOTE)
    assert token is not None and quote(token, safe="") == token

    send_guest_ticket_confirmation(EMAIL, token, notes_event.name, "Free")

    (link,) = {word for word in str(mail.outbox[0].body).split() if "token=" in word}
    (linked,) = parse_qs(urlsplit(link).query)["token"]
    response = _post("confirm_guest_action", {"token": linked})
    assert response.status_code == 200, response.content
    assert {ticket.note for ticket in Ticket.objects.all()} == {NOTE}
