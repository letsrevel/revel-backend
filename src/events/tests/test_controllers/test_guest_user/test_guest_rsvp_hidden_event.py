"""Guest "no" and "maybe" for an event that the request cannot open: unknown, or hidden."""

import typing as t
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from events.service.guest import validate_and_decode_guest_token

pytestmark = pytest.mark.django_db

EMAIL = "gwen@example.com"


@pytest.fixture
def hidden_event(guest_event: Event) -> Event:
    """A private event that an anonymous request without a link cannot open."""
    guest_event.visibility = Event.Visibility.PRIVATE
    guest_event.event_type = Event.EventType.PRIVATE
    guest_event.save(update_fields=["visibility", "event_type"])
    return guest_event


@pytest.fixture
def send_mail() -> t.Iterator[Mock]:
    with patch("events.tasks.send_guest_rsvp_confirmation.delay") as mock:
        yield mock


def _account(email: str = EMAIL, *, guest: bool = True, is_active: bool = True) -> RevelUser:
    return RevelUser.objects.create(username=email, email=email, guest=guest, is_active=is_active)


def _answered(user: RevelUser, event: Event, status: str = EventRSVP.RsvpStatus.YES) -> EventRSVP:
    return EventRSVP.objects.create(user=user, event=event, status=status)


@pytest.fixture
def ask(django_capture_on_commit_callbacks: t.Any) -> t.Callable[..., t.Any]:
    def _ask(event_id: UUID, answer: str = "no", email: str = EMAIL, **extra: t.Any) -> t.Any:
        url = reverse("api:guest_rsvp", kwargs={"event_id": event_id, "answer": answer})
        payload = {"email": email, "first_name": "Gwen", "last_name": "Guest", **extra}
        with django_capture_on_commit_callbacks(execute=True):
            return Client().post(url, data=payload, content_type="application/json")

    return _ask


@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_a_guest_with_a_yes_gets_the_email_and_can_change_the_answer(
    hidden_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock, answer: str
) -> None:
    """The mailed link saves the answer, frees the place and moves the waitlist."""
    guest = _account()
    rsvp = _answered(guest, hidden_event)

    response = ask(hidden_event.pk, answer, email="Gwen@Example.com")

    assert response.status_code == 200
    send_mail.assert_called_once()
    email, token, event_name = send_mail.call_args.args
    assert (email, event_name) == (EMAIL, hidden_event.name)
    rsvp.refresh_from_db()
    assert rsvp.status == EventRSVP.RsvpStatus.YES  # nothing is saved before the confirmation

    with patch("events.service.event_manager.manager.enqueue_waitlist_processing") as waitlist:
        confirmed = Client().post(
            reverse("api:confirm_guest_action"), data={"token": token}, content_type="application/json"
        )

    assert confirmed.status_code == 200, confirmed.content
    rsvp.refresh_from_db()
    assert rsvp.status == answer
    waitlist.assert_called_once_with(hidden_event.pk)


@pytest.mark.parametrize(
    "case",
    [
        "stranger",
        "unknown_event",
        "full_account",
        "inactive_guest",
        "guest_without_a_yes",
        "yes_on_another_event",
        "guest_access_off",
        "ticket_event",
        "template",
    ],
)
def test_no_other_request_can_be_told_apart(
    hidden_event: Event, public_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock, case: str
) -> None:
    """Each case gets the response of an accepted request, byte for byte, and no email."""
    accepted = ask(public_event.pk, email="accepted@example.com")
    assert accepted.status_code == 200
    send_mail.reset_mock()
    event_id = hidden_event.pk
    if case == "unknown_event":
        _answered(_account(), hidden_event)
        event_id = uuid4()
    elif case == "full_account":
        _answered(_account(guest=False), hidden_event)
    elif case == "inactive_guest":
        _answered(_account(is_active=False), hidden_event)
    elif case == "guest_without_a_yes":
        _answered(_account(), hidden_event, EventRSVP.RsvpStatus.MAYBE)
    elif case == "yes_on_another_event":
        _answered(_account(), public_event)
    elif case != "stranger":
        _answered(_account(), hidden_event)
        changes: dict[str, dict[str, t.Any]] = {
            "guest_access_off": {"can_attend_without_login": False},
            "ticket_event": {"requires_ticket": True},
            "template": {"is_template": True, "status": Event.EventStatus.DRAFT},
        }
        Event.objects.filter(pk=hidden_event.pk).update(**changes[case])
    users = RevelUser.objects.count()

    response = ask(event_id, note="see you")

    assert (response.status_code, response.content) == (accepted.status_code, accepted.content)
    send_mail.assert_not_called()
    assert RevelUser.objects.count() == users


@pytest.fixture
def public_event(guest_event: Event) -> Event:
    """A second event that every request can open."""
    return Event.objects.create(
        organization=guest_event.organization,
        name="Open Evening",
        slug="open-evening",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        start=guest_event.start,
        end=guest_event.end,
        can_attend_without_login=True,
        requires_ticket=False,
    )


@pytest.mark.parametrize("accepts_notes", [True, False])
def test_the_note_is_kept_only_when_the_event_accepts_notes(
    hidden_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock, accepts_notes: bool
) -> None:
    Event.objects.filter(pk=hidden_event.pk).update(accept_rsvp_notes=accepts_notes)
    _answered(_account(), hidden_event)

    assert ask(hidden_event.pk, note="I am ill").status_code == 200

    payload = validate_and_decode_guest_token(send_mail.call_args.args[1])
    assert getattr(payload, "note") == ("I am ill" if accepts_notes else "")


@pytest.mark.parametrize("reachable", [True, False], ids=["refused", "hidden"])
def test_a_mail_queue_error_does_not_change_the_answer(
    hidden_event: Event, public_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock, reachable: bool
) -> None:
    """The mail of a person who said yes cannot be queued: the response is the one of every other request."""
    event = public_event if reachable else hidden_event
    if reachable:  # the request opens the event, and the rules refuse a guest
        Event.objects.filter(pk=event.pk).update(event_type=Event.EventType.MEMBERS_ONLY)
    _answered(_account(), event)
    stranger = ask(event.pk, email="stranger@example.com")
    send_mail.assert_not_called()
    send_mail.side_effect = ConnectionError("no broker")

    response = ask(event.pk)

    send_mail.assert_called_once()
    assert (response.status_code, response.content) == (stranger.status_code, stranger.content) and (
        response.status_code == 200
    )


def test_a_yes_to_a_hidden_event_is_not_found(
    hidden_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock
) -> None:
    """Control: "yes" keeps its 404."""
    _answered(_account(), hidden_event)

    assert ask(hidden_event.pk, "yes").status_code == 404
    send_mail.assert_not_called()


@pytest.mark.parametrize("known", [True, False])
def test_the_bot_check_comes_first(
    hidden_event: Event, ask: t.Callable[..., t.Any], send_mail: Mock, settings: t.Any, known: bool
) -> None:
    """A failed bot check gives the same refusal for a known and an unknown event."""
    settings.TURNSTILE_SITE_KEY = "site-key"
    settings.TURNSTILE_SECRET_KEY = "secret-key"
    _answered(_account(), hidden_event)
    refused = MagicMock(is_success=True, is_server_error=False, status_code=200)
    refused.json.return_value = {"success": False, "error-codes": ["x"]}

    with patch("accounts.service.turnstile.httpx.post", return_value=refused):
        response = ask(hidden_event.pk if known else uuid4(), turnstile_token="bad")

    assert response.status_code == 400
    assert response.json()["detail"] == "Bot verification failed. Please try again."
    send_mail.assert_not_called()
