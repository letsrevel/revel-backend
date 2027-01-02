"""An anonymous guest request at a full event or a sold out tier gets the same answer for every address."""

import typing as t
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from api.tests.helpers.access import TIER_KINDS, assert_accepted, buy, guest_buy, guest_rsvp, rsvp
from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, TicketTier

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


def _full(organizer: Organizer, path: str, limit: str, questionnaires: str) -> tuple[Event, TicketTier | None]:
    """One place, and somebody has it. ``questionnaires``: guest questionnaires off, on, or on with a questionnaire."""
    fields: dict[str, t.Any] = {
        "can_attend_without_login": True,
        "accept_guest_questionnaires": questionnaires != "off",
    }
    if limit == "event":
        fields["max_attendees"] = 1
    if path == "rsvp":
        event = organizer.event(**fields)
        assert_accepted(rsvp(person("first"), event))
        tier = None
    else:
        if path == "online":
            organizer.take_online_payments()
        event = organizer.event(requires_ticket=True, **fields)
        tier = organizer.tier(event, **TIER_KINDS[path], **({"total_quantity": 1} if limit == "tier" else {}))
        assert_accepted(buy(person("first"), tier))
    if questionnaires == "screened":
        organizer.questionnaire(event)
    return event, tier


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

    plain, invited = (
        guest_rsvp(email, event) if tier is None else guest_buy(email, tier) for email in (PLAIN, INVITED)
    )

    assert (invited.status_code, invited.json()) == (plain.status_code, plain.json())
