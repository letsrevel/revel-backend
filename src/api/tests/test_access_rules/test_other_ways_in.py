"""The same rules apply on Telegram, on an organization's own domain, on the seat map and for outside listings."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    act,
    assert_accepted,
    assert_active_tickets,
    assert_guest_left_no_trace,
    assert_no_place,
    assert_refused,
    buy,
    buy_pass,
    confirm_from_email,
    guest_details,
    join_waitlist,
    places,
    rsvp,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.telegram import link_telegram, press
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventWaitList,
    OrganizationDomain,
    TicketTier,
)
from events.service import custom_domain_service
from events.tests.access_helpers import client_for
from events.tests.cart_helpers import to_cart
from integrations import registry
from integrations.service import connection_service
from integrations.tests.fake_provider import FakeProvider
from mcp_server.tests.conftest import McpClient, make_token
from oauth.models import OAuthApplication
from oauth.tests.conftest import oauth_app, oauth_provider, rsa_private_key_pem  # noqa: F401  (fixtures)

pytestmark = pytest.mark.django_db


# ---- Telegram ----


def _telegram_person(name: str, telegram_id: int = 4242) -> RevelUser:
    user = person(name)
    link_telegram(user, telegram_id)
    return user


def _refusing_event(organizer: Organizer, kind: str) -> Event:
    """An event that refuses a yes from a person without any relation to the organization."""
    past = timezone.now() - timedelta(hours=1)
    fields: dict[str, dict[str, t.Any]] = {
        "members_only": {"event_type": "members-only"},
        "private": {"event_type": "private"},
        "full": {"max_attendees": 1},
        "ticketed": {"requires_ticket": True},
        "hidden": {"visibility": "private"},
        "full_profile": {"requires_full_profile": True},
    }
    event = organizer.event(**fields.get(kind, {}))
    if kind == "full":
        assert_accepted(rsvp(person("early"), event))
    elif kind in ("closed", "cancelled"):
        organizer.set_status(event, kind)
    elif kind == "late":
        Event.objects.filter(pk=event.pk).update(rsvp_before=past)
    elif kind == "ticketed":
        organizer.tier(event)
    return event


@pytest.mark.parametrize(
    ("kind", "code", "next_step"),
    [
        ("members_only", "members_only", "become_member"),
        ("private", "requires_invitation", None),
        ("full", "event_is_full", None),
        ("closed", "event_is_not_open", "wait_for_event_to_open"),
        ("cancelled", "event_is_not_open", "wait_for_event_to_open"),
        ("late", "rsvp_deadline_passed", None),
        ("ticketed", "requires_ticket", "purchase_ticket"),
        ("hidden", None, None),
        ("full_profile", "requires_full_profile", "complete_profile"),
    ],
)
def test_a84_telegram_rsvp_is_refused_as_on_the_web(
    organizer: Organizer, kind: str, code: str | None, next_step: str | None
) -> None:
    """The bot refuses a yes for the same reason as the web page. It saves a yes for an open event."""
    event, ordinary = _refusing_event(organizer, kind), organizer.event()
    ana = _telegram_person("ana")
    web = rsvp(ana, event)

    replies = press(ana, f"rsvp:{event.pk}:yes")

    if code is None:
        assert web.status_code == 404, web.content
        assert replies == ["❌ This event is not available."]
    else:
        body = assert_refused(web, code, next_step)
        assert len(replies) == 1
        assert body["reason"] in replies[0]
    assert_no_place(ana, event)
    press(ana, f"rsvp:{ordinary.pk}:yes")
    assert places(ana, ordinary) == (0, 1)


def test_a84_telegram_waitlist_follows_the_rules(organizer: Organizer) -> None:
    """On a full members-only event the bot puts a member on the waitlist and refuses somebody else."""
    event = organizer.event(event_type="members-only", max_attendees=1)
    organizer.open_waitlist(event)
    early, member = person("early"), _telegram_person("member", 1001)
    stranger = _telegram_person("stranger", 1002)
    for user in (early, member):
        organizer.add_member(user)
    assert_accepted(rsvp(early, event))
    web = join_waitlist(stranger, event)
    assert web.status_code == 400, web.content

    refused = press(stranger, f"join_waitlist:{event.pk}")

    assert len(refused) == 1
    assert "not eligible to join the waitlist" in refused[0]
    assert "Only members are allowed." in refused[0]
    assert not EventWaitList.objects.filter(event=event, user=stranger).exists()
    press(member, f"join_waitlist:{event.pk}")
    assert EventWaitList.objects.filter(event=event, user=member).exists()


# ---- an organization's own domain ----

_HOST = "tickets.house-of-rules.example"
_ORIGIN = f"https://{_HOST}"


def _on_domain(user: RevelUser | None, url_name: str, payload: t.Any = None, **url_kwargs: t.Any) -> t.Any:
    """POST as the pages of the organization's domain do, and check that the domain is recognized."""
    client = client_for(user) if user else Client()
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = client.post(
            reverse(f"api:{url_name}", kwargs=url_kwargs),
            data=json.dumps(payload if payload is not None else {}),
            content_type="application/json",
            headers={"Origin": _ORIGIN},
        )
    assert response["Access-Control-Allow-Origin"] == _ORIGIN
    return response


def _activate_domain(organizer: Organizer, settings: t.Any) -> None:
    settings.CORS_ALLOW_ALL_ORIGINS = False  # with DEBUG every origin is allowed, and _on_domain would prove nothing
    organization = organizer.organization
    organization.custom_domain_enabled = True
    organization.save(update_fields=["custom_domain_enabled"])
    domain = OrganizationDomain.objects.create(organization=organization, hostname=_HOST)
    with TestCase.captureOnCommitCallbacks(execute=True):
        custom_domain_service.activate_domain(domain)


def test_a86_a_banned_account_finds_no_event_on_the_domain(organizer: Organizer, settings: t.Any) -> None:
    """A banned account cannot answer or buy on the organization's domain. Somebody else can."""
    _activate_domain(organizer, settings)
    party, concert = organizer.event(), organizer.event(requires_ticket=True)
    tier = organizer.tier(concert)
    banned, welcome = person("ben"), person("ana")
    organizer.ban(banned.email)
    cart = to_cart(tier, {"tickets": [{"guest_name": "Holder"}]})

    refused_answer = _on_domain(banned, "rsvp_event", event_id=party.pk, answer="yes")
    refused_cart = _on_domain(banned, "multi_tier_checkout", cart, event_id=concert.pk)

    assert (refused_answer.status_code, refused_cart.status_code) == (404, 404)
    assert_no_place(banned, party)
    assert_no_place(banned, concert)
    assert_accepted(_on_domain(welcome, "rsvp_event", event_id=party.pk, answer="yes"))
    assert_accepted(_on_domain(welcome, "multi_tier_checkout", cart, event_id=concert.pk))
    assert places(welcome, party) == (0, 1)
    assert_active_tickets(welcome, concert)


def test_a86_a_banned_guest_address_is_refused_on_the_domain(organizer: Organizer, settings: t.Any) -> None:
    """A banned email address cannot answer or buy as a guest on the organization's domain. Another one can."""
    _activate_domain(organizer, settings)
    party = organizer.event(can_attend_without_login=True)
    concert = organizer.event(requires_ticket=True, can_attend_without_login=True)
    tier = organizer.tier(concert)
    banned, welcome = "banned@example.com", "welcome@example.com"
    organizer.ban(banned)

    refused_answer = _on_domain(None, "guest_rsvp", guest_details(banned), event_id=party.pk, answer="yes")
    cart = to_cart(tier, guest_details(banned, tickets=[{"guest_name": "Holder"}]))
    refused_cart = _on_domain(None, "guest_multi_tier_checkout", cart, event_id=concert.pk)

    for refused in (refused_answer, refused_cart):
        assert_refused(refused, "blacklisted")
    assert_guest_left_no_trace(banned, party)
    assert_guest_left_no_trace(banned, concert)

    assert_accepted(_on_domain(None, "guest_rsvp", guest_details(welcome), event_id=party.pk, answer="yes"))
    assert_accepted(confirm_from_email(welcome))
    cart = to_cart(tier, guest_details(welcome, tickets=[{"guest_name": "Holder"}]))
    assert_accepted(_on_domain(None, "guest_multi_tier_checkout", cart, event_id=concert.pk))
    assert_accepted(confirm_from_email(welcome))
    assert places(welcome, party) == (0, 1)
    assert_active_tickets(welcome, concert)


# ---- the seat map ----


def _seated_event(organizer: Organizer, **fields: t.Any) -> tuple[Event, TicketTier, str]:
    """A ticketed event with a seat map, a tier where the buyer picks the seat, and the id of a free seat."""
    hall = organizer.hall()
    event = organizer.event(requires_ticket=True, venue_id=hall.venue_id, can_attend_without_login=True, **fields)
    tier = organizer.tier(event, seat_assignment_mode="user_choice", sector_id=hall.sector_id)
    return event, tier, hall.seat_ids[0]


def _hold_and_check_out(user: RevelUser | None, tier: TicketTier, seat_id: str) -> tuple[t.Any, t.Any]:
    """Hold a seat, then check it out in the same browser."""
    client = client_for(user) if user else Client()
    cart = to_cart(tier, {"tickets": [{"guest_name": "Holder", "seat_id": seat_id}]})
    if user is None:
        cart |= guest_details("guest@example.com")
    url_name = "multi_tier_checkout" if user else "guest_multi_tier_checkout"
    with TestCase.captureOnCommitCallbacks(execute=True):
        held = client.post(
            reverse("api:event_seating_hold", kwargs={"event_id": tier.event_id}),
            data={"seat_ids": [seat_id]},
            content_type="application/json",
        )
        bought = client.post(
            reverse(f"api:{url_name}", kwargs={"event_id": tier.event_id}),
            data=cart,
            content_type="application/json",
        )
    return held, bought


def _assert_held(response: t.Any, seat_id: str) -> None:
    assert response.status_code == 200, response.content
    assert response.json()["held_seat_ids"] == [seat_id]


@pytest.mark.parametrize("who", ["signed_in", "signed_out"])
@pytest.mark.parametrize(
    ("event_type", "code", "next_step"),
    [("private", "requires_invitation", None), ("members-only", "members_only", "become_member")],
)
def test_a87_a_seat_hold_does_not_open_the_checkout(
    organizer: Organizer, who: str, event_type: str, code: str, next_step: str | None
) -> None:
    """A seat can be held on a private or members-only event, but the checkout still refuses."""
    closed_event, closed_tier, closed_seat = _seated_event(organizer, event_type=event_type)
    public_event, public_tier, public_seat = _seated_event(organizer)
    user = person("ana") if who == "signed_in" else None
    buyer: RevelUser | str = user or "guest@example.com"

    held, bought = _hold_and_check_out(user, closed_tier, closed_seat)

    _assert_held(held, closed_seat)
    assert_refused(bought, code, next_step)
    if user is None:
        assert_guest_left_no_trace("guest@example.com", closed_event)
    else:
        assert_no_place(user, closed_event)

    held, bought = _hold_and_check_out(user, public_tier, public_seat)
    _assert_held(held, public_seat)
    assert_accepted(bought)
    if user is None:
        assert_accepted(confirm_from_email("guest@example.com"))
    assert_active_tickets(buyer, public_event)


@pytest.mark.parametrize(
    ("state", "code", "next_step"),
    [
        ("closed", "event_is_not_open", "wait_for_event_to_open"),
        ("cancelled", "event_is_not_open", "wait_for_event_to_open"),
        ("finished", "event_has_finished", None),
        ("full", "event_is_full", None),
    ],
)
def test_a88_a_seat_hold_does_not_reopen_an_event(
    organizer: Organizer, state: str, code: str, next_step: str | None
) -> None:
    """A seat can be held on a closed, cancelled, finished or full event, but the checkout refuses."""
    event, tier, seat = _seated_event(organizer, **({"max_attendees": 1} if state == "full" else {}))
    open_event, open_tier, open_seat = _seated_event(organizer)
    ana = person("ana")
    if state == "full":
        assert_accepted(buy(person("early"), organizer.tier(event, name="Standing")))
    elif state == "finished":
        now = timezone.now()
        Event.objects.filter(pk=event.pk).update(start=now - timedelta(hours=5), end=now - timedelta(minutes=1))
    else:
        organizer.set_status(event, state)

    held, bought = _hold_and_check_out(ana, tier, seat)

    _assert_held(held, seat)
    assert_refused(bought, code, next_step)
    assert_no_place(ana, event)
    held, bought = _hold_and_check_out(ana, open_tier, open_seat)
    _assert_held(held, open_seat)
    assert_accepted(bought)
    assert_active_tickets(ana, open_event)


# ---- an assistant of the organizer ----


def test_a90_the_assistant_gives_pass_tickets_only_after_the_confirmation(
    organizer: Organizer,
    settings: t.Any,
    oauth_app: OAuthApplication,  # noqa: F811
) -> None:
    """Adding an event to a pass through the assistant shows a preview first. The confirmed call gives the ticket."""
    settings.MCP_ENABLED = settings.MCP_WRITE_TOOLS = True
    series = organizer.series()
    events = [organizer.event(requires_ticket=True, event_series_id=str(series.pk)) for _ in range(3)]
    tiers = [organizer.tier(event) for event in events]
    series_pass = organizer.series_pass(series, tiers[:2])
    ana = person("ana")
    assert_accepted(buy_pass(ana, series_pass))
    assistant = McpClient(make_token(organizer.owner, oauth_app))
    arguments: dict[str, t.Any] = {
        "event_id": str(events[2].pk),
        "series_pass_links": [{"series_pass_id": str(series_pass.pk), "tier_id": str(tiers[2].pk)}],
    }

    with TestCase.captureOnCommitCallbacks(execute=True):
        preview = assistant.call("update_event", arguments)

    assert "isError" not in preview, preview
    assert preview["structuredContent"]["preview"] is True
    assert_no_place(ana, events[2])
    with TestCase.captureOnCommitCallbacks(execute=True):
        confirmed = assistant.call("update_event", {**arguments, "confirm": True})
    assert "isError" not in confirmed, confirmed
    assert_active_tickets(ana, events[2])


# ---- listings on an outside platform ----


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    """The fake outside platform, registered as ``fake``."""
    provider = FakeProvider()
    monkeypatch.setattr(registry, "PROVIDERS", {"fake": provider})
    return provider


def _live_listing(organizer: Organizer) -> tuple[Event, TicketTier]:
    """A ticketed event that is on sale outside, with a connection that sends every change to the platform."""
    start = connection_service.begin_connect(organizer.organization, organizer.owner, "fake")
    connection_service.complete_connect(start.state, "code")
    organizer.do("PATCH", "integration_update", {"auto_sync": True}, slug=organizer.slug, provider="fake")
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event, name="Door", payment_method="online", price="10", total_quantity=20)
    pushed = act(organizer.owner, "POST", "event_integration_push", event_id=event.pk, provider="fake")
    assert pushed.status_code == 202, pushed.content
    published = act(organizer.owner, "POST", "event_integration_publish", event_id=event.pk, provider="fake")
    assert published.status_code == 200, published.content
    return event, tier


def _outside_classes(platform: FakeProvider) -> list[tuple[str, bool]]:
    (listing,) = platform.events.values()
    return [(ticket_class.name, ticket_class.hidden) for ticket_class in listing.ticket_classes]


@pytest.mark.parametrize("sold", [0, 2], ids=["unsold", "sold"])
def test_a95_a_members_tier_stops_selling_outside(organizer: Organizer, platform: FakeProvider, sold: int) -> None:
    """A tier that becomes members-only is removed outside, or hidden there when tickets were sold."""
    event, tier = _live_listing(organizer)
    assert _outside_classes(platform) == [("Door", False)]
    (listing,) = platform.events.values()
    listing.ticket_classes[0].quantity_sold = sold

    organizer.do("PUT", "update_ticket_tier", {"purchasable_by": "members"}, event_id=event.pk, tier_id=tier.pk)

    assert _outside_classes(platform) == ([("Door", True)] if sold else [])


def test_a96_a_cancelled_event_is_cancelled_outside(organizer: Organizer, platform: FakeProvider) -> None:
    """The outside listing is cancelled together with the event."""
    event, _ = _live_listing(organizer)
    (listing,) = platform.events.values()
    assert listing.status == "live"

    organizer.set_status(event, "cancelled")

    assert listing.remote_id is not None
    assert platform.events[listing.remote_id].status == "cancelled"
    assert ("cancel_event", listing.remote_id) in platform.calls
