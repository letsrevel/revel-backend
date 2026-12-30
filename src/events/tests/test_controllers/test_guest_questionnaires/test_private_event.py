"""A guest answers, is approved and attends with one invitation link that has one use (#2118)."""

import typing as t
from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import confirm_from_email, guest_buy, guest_rsvp
from api.tests.helpers.http import send_mail_to_real_addresses
from events.models import Event, EventInvitation, EventRSVP, EventToken, Ticket, TicketTier
from questionnaires.models import QuestionnaireSubmission

from .conftest import EMAIL, Form, Sent, confirm, delete_answers

pytestmark = pytest.mark.django_db


@pytest.fixture
def link(open_event: Event, form: Form) -> EventToken:
    send_mail_to_real_addresses()
    Event.objects.filter(pk=open_event.pk).update(
        visibility=Event.Visibility.PRIVATE, event_type=Event.EventType.PRIVATE
    )
    open_event.refresh_from_db()
    return EventToken.objects.create(
        event=open_event, issuer=open_event.organization.owner, max_uses=1, invitation_payload={}
    )


def _attend(event: Event, path: str, email: str, link: str) -> t.Any:
    """Ask for a place without an account: an RSVP or one free ticket."""
    if path == "rsvp":
        return guest_rsvp(email, event, link=link)
    return guest_buy(email, TicketTier.objects.get(event=event, name="Free"), link=link)


def _prepare(event: Event, path: str) -> None:
    if path == "rsvp":
        return
    Event.objects.filter(pk=event.pk).update(requires_ticket=True)
    event.refresh_from_db()
    TicketTier.objects.create(
        event=event, name="Free", payment_method=TicketTier.PaymentMethod.FREE, visibility=TicketTier.Visibility.PUBLIC
    )


@pytest.mark.parametrize("path", ["rsvp", "free_ticket"])
def test_one_link_covers_the_answers_and_the_place(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    path: str,
) -> None:
    _prepare(open_event, path)
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    confirmed = click(sent.token)
    assert confirmed.status_code == 200
    assert confirmed.json()["event_token"] == link.pk
    link.refresh_from_db()
    assert link.uses == 0
    assert not EventInvitation.objects.exists()

    mail.outbox.clear()
    response = _attend(open_event, path, EMAIL, link.pk)
    assert response.status_code == 200, response.content
    assert confirm_from_email(EMAIL).status_code == 200

    user = RevelUser.objects.get(email=EMAIL)
    model: t.Any = EventRSVP if path == "rsvp" else Ticket
    assert model.objects.filter(user=user, event=open_event).count() == 1
    link.refresh_from_db()
    assert link.uses == 1


@pytest.mark.parametrize("end", ["used_up", "expired", "deleted"])
def test_a_link_that_ended_after_the_request(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent], end: str
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    if end == "deleted":
        link.delete()
    elif end == "used_up":
        EventToken.objects.filter(pk=link.pk).update(uses=1)
    else:
        EventToken.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))

    response = confirm(sent.token)

    assert response.status_code == 400
    assert response.json()["code"] == "guest_questionnaires_closed"
    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.parametrize("valid", [True, False])
def test_the_link_waives_the_deadline_at_the_click_while_it_is_valid(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], valid: bool
) -> None:
    waiver = EventToken.objects.create(
        event=open_event,
        issuer=open_event.organization.owner,
        max_uses=1,
        invitation_payload={"waives_apply_deadline": True},
    )
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=waiver.pk)
    Event.objects.filter(pk=open_event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))
    if not valid:
        EventToken.objects.filter(pk=waiver.pk).update(uses=1)

    response = confirm(sent.token)

    if valid:
        assert response.status_code == 200
    else:
        assert response.json()["code"] == "guest_questionnaires_deadline_passed"


def test_a_refusal_returns_the_link_only_while_the_answers_wait(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    Event.objects.filter(pk=open_event.pk).update(accept_guest_questionnaires=False)

    assert confirm(sent.token).json()["event_token"] == link.pk

    assert delete_answers(sent.delete_token).status_code == 204
    gone = confirm(sent.token).json()
    assert (gone["code"], gone["event_token"]) == ("guest_questionnaires_expired", None)


def test_a_link_of_another_event_is_not_returned(
    open_event: Event, form: Form, event: Event, send_answers: t.Callable[..., Sent]
) -> None:
    other = EventToken.objects.create(event=event, issuer=event.organization.owner, invitation_payload={})
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=other.pk)

    assert confirm(sent.token).json()["event_token"] is None


@pytest.mark.parametrize("path", ["rsvp", "free_ticket"])
def test_asking_for_a_place_before_the_answers_does_not_use_the_link(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent], path: str
) -> None:
    _prepare(open_event, path)
    mail.outbox.clear()

    assert _attend(open_event, path, EMAIL, link.pk).status_code == 200
    refused = confirm_from_email(EMAIL)

    assert refused.status_code == 400
    assert refused.json()["reason_code"] == "questionnaire_missing"
    link.refresh_from_db()
    assert link.uses == 0
    send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)  # still open to the guest


@pytest.mark.parametrize("answer", ["yes", "no", "maybe"])
def test_the_use_of_the_link_is_the_same_for_every_address(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    answer: t.Literal["yes", "no", "maybe"],
) -> None:
    assert click(send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk).token).status_code == 200

    for email in ("unknown@example.com", EMAIL):
        assert guest_rsvp(email, open_event, answer, link=link.pk).status_code == 200
        link.refresh_from_db()
        assert link.uses == 0
    assert not EventInvitation.objects.exists()
