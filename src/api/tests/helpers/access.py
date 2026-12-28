"""Who gets a place, and who does not: the steps of a person, over HTTP, and the checks of the answer.

A person is a ``RevelUser``; ``None`` is somebody who is not signed in. Every step runs the work that the request
queued for after its commit (waitlist, mails, released places), as in a real request.
"""

import json
import typing as t

from django.core import mail
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from api.tests.helpers.http import mailed_token
from events.models import Event, EventInvitation, EventRSVP, OrganizationQuestionnaire, SeriesPass, Ticket, TicketTier
from events.tests.access_helpers import client_for
from events.tests.cart_helpers import to_cart
from events.tests.payment_step_helpers import pay, session_step
from revel.celery import app as celery_app

Answer = t.Literal["yes", "no", "maybe"]

#: Every way to pay for a ticket, as fields of ``Organizer.tier``. The online ones need ``take_online_payments``.
TIER_KINDS: dict[str, dict[str, t.Any]] = {
    "free": {},
    "offline": {"payment_method": "offline", "price": "25"},
    "at_the_door": {"payment_method": "at_the_door", "price": "25"},
    "online": {"payment_method": "online", "price": "25"},
    "pay_what_you_can": {
        "payment_method": "online",
        "price_type": "pwyc",
        "price": "10",
        "pwyc_min": "5",
        "pwyc_max": "50",
    },
}


def act(
    person: RevelUser | None,
    method: str,
    url_name: str,
    payload: t.Any = None,
    *,
    link: str | None = None,
    **url_kwargs: t.Any,
) -> t.Any:
    """Call a route as ``person`` and run its after-commit work. ``link`` is the code of an event link."""
    client = client_for(person) if person else Client()
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.generic(
            method,
            reverse(f"api:{url_name}", kwargs=url_kwargs),
            data=json.dumps(payload if payload is not None else {}),
            content_type="application/json",
            headers={"X-Event-Token": link} if link else None,
        )


def run_job(name: str, *args: t.Any, **kwargs: t.Any) -> None:
    """Run a scheduled job by its registered name, with its after-commit work."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        celery_app.tasks[name].apply(args=args, kwargs=kwargs, throw=True)


# ---- the steps of a person ----


def status_of(person: RevelUser, event: Event) -> dict[str, t.Any]:
    """What the event page tells ``person`` now."""
    response = act(person, "GET", "get_my_event_status", event_id=event.pk)
    assert response.status_code == 200, response.content
    return t.cast(dict[str, t.Any], response.json())


def rsvp(person: RevelUser, event: Event, answer: Answer = "yes", *, link: str | None = None) -> t.Any:
    """Answer an RSVP event."""
    return act(person, "POST", "rsvp_event", link=link, event_id=event.pk, answer=answer)


def buy(person: RevelUser, tier: TicketTier, count: int = 1, *, link: str | None = None, **cart: t.Any) -> t.Any:
    """Check out ``count`` tickets of ``tier``."""
    tickets = [{"guest_name": f"Holder {number}"} for number in range(count)]
    payload = to_cart(tier, {"tickets": tickets, **cart})
    return act(person, "POST", "multi_tier_checkout", payload, link=link, event_id=tier.event_id)


def buy_pass(person: RevelUser, series_pass: SeriesPass) -> t.Any:
    """Check out a series pass."""
    return act(person, "POST", "checkout_series_pass", pass_id=series_pass.pk)


def join_waitlist(person: RevelUser, event: Event) -> t.Any:
    """Join the waitlist of a full event."""
    return act(person, "POST", "join_waitlist", event_id=event.pk)


def guest_details(email: str, **extra: t.Any) -> dict[str, t.Any]:
    """What a person without an account fills in."""
    return {"email": email, "first_name": "Gwen", "last_name": "Guestwright", **extra}


def guest_rsvp(email: str, event: Event, answer: Answer = "yes", *, link: str | None = None) -> t.Any:
    """Answer an RSVP event without an account; :func:`confirm_from_email` makes it count."""
    return act(None, "POST", "guest_rsvp", guest_details(email), link=link, event_id=event.pk, answer=answer)


def guest_buy(email: str, tier: TicketTier, count: int = 1, *, link: str | None = None) -> t.Any:
    """Check out without an account; a cart that is not paid online needs :func:`confirm_from_email`."""
    tickets = [{"guest_name": f"Holder {number}"} for number in range(count)]
    payload = to_cart(tier, {**guest_details(email), "tickets": tickets})
    return act(None, "POST", "guest_multi_tier_checkout", payload, link=link, event_id=tier.event_id)


def confirm_from_email(email: str) -> t.Any:
    """Open the newest link that was mailed to a guest. Needs ``send_mail_to_real_addresses``."""
    return act(None, "POST", "confirm_guest_action", {"token": mailed_token(email, "/events/confirm-action")})


def claim(person: RevelUser, link: str) -> t.Any:
    """Accept an event link."""
    return act(person, "POST", "event_claim_invitation", token=link)


def cart_fields(kind: str) -> dict[str, t.Any]:
    """What the buyer adds to the cart for a tier of ``kind``: the price that they choose."""
    return {"pwyc_amount": "15"} if kind == "pay_what_you_can" else {}


def buy_to_the_end(person: RevelUser, tier: TicketTier, kind: str) -> None:
    """Buy one ticket of a tier of ``kind``, pay if it is paid online, and check the ticket."""
    body = assert_accepted(buy(person, tier, **cart_fields(kind)))
    if kind in ("online", "pay_what_you_can"):
        assert body["requires_payment"] is True
        url = assert_accepted(session_step(person, body["reservation_id"]))["checkout_url"]
        assert pay(url.rsplit("/", 1)[-1], 1500 if kind == "pay_what_you_can" else 2500).status_code == 200
    if kind == "offline":  # staff confirm the payment later
        states = list(Ticket.objects.filter(event=tier.event_id, user=person).values_list("status", flat=True))
        assert states == [Ticket.TicketStatus.PENDING]
    else:
        assert_active_tickets(person, tier.event)


# ---- the questionnaire: a person answers, staff decide ----


def submit(person: RevelUser | None, event: Event, questionnaire: OrganizationQuestionnaire) -> t.Any:
    """Hand in the questionnaire (without questions) through the page of ``event``."""
    inner = questionnaire.questionnaire_id
    payload = {"questionnaire_id": str(inner), "status": "ready"}
    return act(person, "POST", "submit_questionnaire", payload, event_id=event.pk, questionnaire_id=inner)


def review(questionnaire: OrganizationQuestionnaire, person: RevelUser, verdict: str) -> None:
    """The owner decides on the newest answers of ``person``: ``"approved"`` or ``"rejected"``."""
    submission = questionnaire.questionnaire.questionnaire_submissions.filter(user=person).latest("submitted_at")
    response = act(
        questionnaire.organization.owner,
        "POST",
        "evaluate_submission",
        {"status": verdict},
        org_questionnaire_id=questionnaire.pk,
        submission_id=submission.pk,
    )
    assert response.status_code == 200, response.content


# ---- the checks ----


def assert_accepted(response: t.Any) -> dict[str, t.Any]:
    """The step went through; return the answer."""
    assert response.status_code in (200, 201), response.content
    return t.cast(dict[str, t.Any], response.json())


def assert_refused(response: t.Any, code: str, next_step: str | None = None) -> dict[str, t.Any]:
    """The rules refused the step for the reason ``code``, and named ``next_step`` (``None``: there is none)."""
    assert response.status_code == 400, response.content
    body = t.cast(dict[str, t.Any], response.json())
    assert (body.get("allowed"), body.get("reason_code"), body.get("next_step")) == (False, code, next_step), body
    return body


def places(person: RevelUser | str, event: Event) -> tuple[int, int]:
    """(tickets that are not cancelled, yes answers) of a person or an email address."""
    owner = {"user": person} if isinstance(person, RevelUser) else {"user__email": person}
    tickets = Ticket.objects.filter(event=event, **owner).exclude(status=Ticket.TicketStatus.CANCELLED)
    answers = EventRSVP.objects.filter(event=event, status=EventRSVP.RsvpStatus.YES, **owner)
    return tickets.count(), answers.count()


def assert_no_place(person: RevelUser | str, event: Event) -> None:
    """The person has no ticket and no yes for ``event``."""
    assert places(person, event) == (0, 0)


def assert_active_tickets(person: RevelUser | str, event: Event, count: int = 1) -> None:
    """The person has exactly ``count`` tickets for ``event``, and all are active."""
    owner = {"user": person} if isinstance(person, RevelUser) else {"user__email": person}
    states = list(Ticket.objects.filter(event=event, **owner).values_list("status", flat=True))
    assert states == [Ticket.TicketStatus.ACTIVE] * count


def assert_guest_left_no_trace(email: str, event: Event) -> None:
    """A refused guest: no account, no place, no invitation and no mail."""
    assert not RevelUser.objects.filter(email=email).exists()
    assert_no_place(email, event)
    assert not EventInvitation.objects.filter(event=event, user__email=email).exists()
    assert [message for message in mail.outbox if email in message.to] == []
