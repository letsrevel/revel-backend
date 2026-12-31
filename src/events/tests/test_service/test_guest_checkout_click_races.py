"""Two clicks at once on the emailed link of a stored guest cart, and a click next to a direct request (#2118).

``transaction=True`` is required: each thread uses its own connection and must see the real commits and lock waits
of the other, which the rollback-wrapped default ``django_db`` transaction cannot provide.

One path stops while it holds the account row, the other starts, and the test waits until it blocks on that row.
"""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitation,
    EventToken,
    Organization,
    OrganizationQuestionnaire,
    Payment,
    Ticket,
    TicketTier,
)
from events.service import guest_ticket_confirmation
from events.tasks import send_guest_ticket_confirmation
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import fake_stripe, make_event, make_stripe_ready, make_tier, post_json
from events.tests.test_service.test_reservation_release_races import _blocks, _locks, _Pause, _Runner
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db(transaction=True)

EMAIL = "gwen@example.com"


@pytest.fixture(autouse=True)
def stripe_api() -> t.Iterator[None]:
    with fake_stripe():
        yield


@pytest.fixture
def tier(organization: Organization) -> TicketTier:
    """The online tier of a screened event; the guest is approved and may have one ticket."""
    make_stripe_ready(organization)
    event = make_event(organization, accept_guest_questionnaires=True, max_tickets_per_user=1)
    questionnaire = Questionnaire.objects.create(name="Screening", status="published", evaluation_mode="manual")
    screening = OrganizationQuestionnaire.objects.create(
        organization=organization, questionnaire=questionnaire, questionnaire_type="admission"
    )
    screening.events.add(event)
    guest = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, guest=True)
    submission = QuestionnaireSubmission.objects.create(questionnaire=questionnaire, user=guest, status="ready")
    QuestionnaireEvaluation.objects.create(submission=submission, status="approved")
    return make_tier(event)


@pytest.fixture
def link(tier: TicketTier) -> EventToken:
    """An invitation link with one use."""
    return EventToken.objects.create(event=tier.event, issuer=tier.event.organization.owner, max_uses=1)


def _order(tier: TicketTier, link: EventToken) -> t.Any:
    payload = to_cart(tier, {"email": EMAIL, "tickets": [{"guest_name": "Gwen"}]})
    client = Client(headers={"X-Event-Token": link.pk})
    return post_json(client, "guest_multi_tier_checkout", payload, event_id=tier.event_id)


def _mailed_token(tier: TicketTier, link: EventToken) -> str:
    with patch.object(send_guest_ticket_confirmation, "delay") as delay:
        response = _order(tier, link)
    assert response.status_code == 200, response.content
    return str(delay.call_args.args[1])


def _click(token: str) -> t.Any:
    return post_json(Client(), "confirm_guest_action", {"token": token})


def _run_next_to_a_click(
    token: str, other: t.Callable[[], t.Any], table: str = "accounts_reveluser"
) -> tuple[t.Any, t.Any]:
    """Start ``other`` right after a click locked a row of ``table``, so it holds the account; return both answers."""
    runner = _Runner()
    pause = _Pause(_locks(table))
    runner.start("click", lambda: _click(token), pause)
    assert pause.reached.wait(timeout=10)
    waiting = _blocks(runner.start("other", other))
    pause.release.set()
    runner.join()
    assert waiting, "the second request did not wait for the account row"
    return runner.assert_ok("click"), runner.assert_ok("other")


def test_two_clicks_at_once_get_the_same_reservation(tier: TicketTier, link: EventToken) -> None:
    """The second click meets a used link, a used token and a full ticket limit: all made by the first one."""
    token = _mailed_token(tier, link)

    first, second = _run_next_to_a_click(token, lambda: _click(token))

    assert first.status_code == 200, first.content
    assert (second.status_code, second.json()) == (200, first.json())
    assert first.json()["requires_payment"] is True
    assert Payment.objects.count() == Ticket.objects.count() == 1
    link.refresh_from_db()
    assert link.uses == 1


def test_a_click_on_a_link_that_just_expired_waits_for_the_click_before_it(tier: TicketTier, link: EventToken) -> None:
    """The first click started in time and is at work. "Order again" would make a second reservation to pay."""
    token = _mailed_token(tier, link)

    def click_late() -> t.Any:
        with patch.object(guest_ticket_confirmation, "timezone") as clock:
            clock.now.return_value = timezone.now() + timedelta(minutes=61)
            return _click(token)

    # The first click is past its own look at the time when it locks the tier.
    first, second = _run_next_to_a_click(token, click_late, table="events_tickettier")

    assert first.status_code == 200, first.content
    assert (second.status_code, second.json()) == (200, first.json())
    assert Payment.objects.count() == 1


@pytest.mark.parametrize("waiving", [False, True], ids=["confirms_first", "reserves_now"])
def test_a_click_next_to_a_direct_request_of_the_same_guest(tier: TicketTier, link: EventToken, waiving: bool) -> None:
    """Both take the account row before the link, so neither waits for the other in a circle."""
    Event.objects.filter(pk=tier.event_id).update(max_tickets_per_user=None)
    TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=None)
    token = _mailed_token(tier, link)
    if waiving:
        EventToken.objects.filter(pk=link.pk).update(invitation_payload={"waives_questionnaire": True})

    with patch.object(send_guest_ticket_confirmation, "delay"):
        clicked, ordered = _run_next_to_a_click(token, lambda: _order(tier, link))

    assert clicked.status_code == 200, clicked.content
    assert clicked.json()["requires_payment"] is True
    assert ordered.status_code == 200, ordered.content
    assert ordered.json()["requires_payment"] is waiving
    assert Payment.objects.count() == (2 if waiving else 1)
    assert EventInvitation.objects.count() == 1
    link.refresh_from_db()
    assert link.uses == 1
