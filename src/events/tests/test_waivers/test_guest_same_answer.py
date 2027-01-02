"""A guest at a full event or a sold out tier: the request and the click on the email link.

The request gets the same answer for every address. Only an invitation link in the request lets it pass. The click
also takes a personal invitation.
"""

import typing as t
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from django.core import mail

from accounts.models import RevelUser
from api.tests.helpers.access import (
    TIER_KINDS,
    assert_accepted,
    assert_no_place,
    buy,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    places,
    rsvp,
)
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, EventToken, TicketTier

pytestmark = pytest.mark.django_db

PLAIN = "plain@example.com"
INVITED = "invited@example.com"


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


def _limited(organizer: Organizer, path: str, limit: str, questionnaires: str) -> tuple[Event, TicketTier | None]:
    """One free place. ``questionnaires``: those of guests are off, on, or on with a questionnaire."""
    fields: dict[str, t.Any] = {
        "can_attend_without_login": True,
        "accept_guest_questionnaires": questionnaires != "off",
    }
    if limit == "event":
        fields["max_attendees"] = 1
    if path == "online":
        organizer.take_online_payments()
    event = organizer.event(requires_ticket=path != "rsvp", **fields)
    if path == "rsvp":
        return event, None
    return event, organizer.tier(event, **TIER_KINDS[path], **({"total_quantity": 1} if limit == "tier" else {}))


def _take_the_place(event: Event, tier: TicketTier | None) -> None:
    first = person("first")
    assert_accepted(rsvp(first, event) if tier is None else buy(first, tier))


def _full(organizer: Organizer, path: str, limit: str, questionnaires: str) -> tuple[Event, TicketTier | None]:
    event, tier = _limited(organizer, path, limit, questionnaires)
    _take_the_place(event, tier)
    if questionnaires == "screened":
        organizer.questionnaire(event)
    return event, tier


def _request(email: str, event: Event, tier: TicketTier | None, *, link: str | None = None) -> t.Any:
    return guest_rsvp(email, event, link=link) if tier is None else guest_buy(email, tier, link=link)


@pytest.mark.parametrize("has_account", [True, False], ids=["known-guest", "unknown-address"])
@pytest.mark.parametrize("questionnaires", ["off", "on", "screened"])
@pytest.mark.parametrize(
    ("path", "limit"),
    [
        ("rsvp", "event"),
        *((path, limit) for path in TIER_KINDS if path != "pay_what_you_can" for limit in ("event", "tier")),
    ],
)
def test_the_request_answers_every_address_alike(
    organizer: Organizer, path: str, limit: str, questionnaires: str, has_account: bool
) -> None:
    event, tier = _full(organizer, path, limit, questionnaires)
    if has_account:
        for email in (PLAIN, INVITED):
            RevelUser.objects.create_user(username=email, email=email, guest=True)
    organizer.invite(event, INVITED, overrides_max_attendees=True)

    mails = len(mail.outbox)

    plain, invited = (_request(email, event, tier) for email in (PLAIN, INVITED))

    assert (invited.status_code, invited.json()) == (plain.status_code, plain.json())
    if limit == "event":
        assert (plain.status_code, plain.json()["reason_code"]) == (400, "event_is_full")
    else:
        assert plain.status_code == 429, plain.content
    assert len(mail.outbox) == mails
    assert_no_place(INVITED, event)


@pytest.mark.parametrize("waives", [True, False], ids=["link-waives", "plain-link"])
@pytest.mark.parametrize("questionnaires", ["off", "on"])
@pytest.mark.parametrize(
    ("path", "limit"), [("rsvp", "event"), ("free", "event"), ("free", "tier"), ("online", "tier")]
)
def test_only_the_link_of_the_request_lets_it_pass(
    organizer: Organizer, path: str, limit: str, questionnaires: str, waives: bool
) -> None:
    """The link decides for every address, also for one with a personal invitation."""
    event, tier = _full(organizer, path, limit, questionnaires)
    organizer.invite(event, INVITED, overrides_max_attendees=True)
    link = organizer.link(event, uses=5, overrides_max_attendees=waives)

    plain, invited = (_request(email, event, tier, link=link) for email in (PLAIN, INVITED))

    assert invited.status_code == plain.status_code
    if not waives:
        assert plain.status_code == (400 if limit == "event" else 429), plain.content
        assert invited.json() == plain.json()
    elif path == "online":
        assert assert_accepted(plain)["requires_payment"] is assert_accepted(invited)["requires_payment"] is True
    else:
        assert assert_accepted(invited) == assert_accepted(plain)
        for email in (PLAIN, INVITED):
            assert_accepted(confirm_from_email(email))
            assert sum(places(email, event)) == 1


def test_a_link_that_grants_no_invitation_does_not_count(organizer: Organizer) -> None:
    event, _ = _full(organizer, "rsvp", "event", "off")
    link = organizer.link(event, uses=5, overrides_max_attendees=True)
    EventToken.objects.filter(pk=link).update(grants_invitation=False)
    organizer.invite(event, INVITED, overrides_max_attendees=True)

    plain, invited = (_request(email, event, None, link=link) for email in (PLAIN, INVITED))

    assert (invited.status_code, invited.json()) == (plain.status_code, plain.json())
    assert plain.json()["reason_code"] == "event_is_full"


def test_the_link_of_another_event_does_not_count(organizer: Organizer) -> None:
    event, _ = _full(organizer, "rsvp", "event", "off")
    link = organizer.link(organizer.event(), overrides_max_attendees=True)
    organizer.invite(event, INVITED, overrides_max_attendees=True)

    assert _request(INVITED, event, None, link=link).status_code == 400


@pytest.mark.parametrize("invited", [True, False], ids=["invited", "not-invited"])
@pytest.mark.parametrize(("path", "limit"), [("rsvp", "event"), ("free", "event"), ("free", "tier")])
def test_the_click_takes_a_personal_invitation(organizer: Organizer, path: str, limit: str, invited: bool) -> None:
    """The last place goes to somebody else between the request and the click."""
    event, tier = _limited(organizer, path, limit, "off")
    if invited:
        organizer.invite(event, INVITED, overrides_max_attendees=True)
    assert_accepted(_request(INVITED, event, tier))
    _take_the_place(event, tier)

    response = confirm_from_email(INVITED)

    if invited:
        assert_accepted(response)
        assert sum(places(INVITED, event)) == 1
    else:
        assert response.status_code == (400 if limit == "event" else 429), response.content
        assert_no_place(INVITED, event)
