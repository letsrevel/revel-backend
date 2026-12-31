"""The answers to event and tier checkboxes on the guest paths (#2071)."""

import datetime
import json
import typing as t
import uuid
from decimal import Decimal
from unittest import mock

import pytest
from django.conf import settings
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from accounts.jwt import create_token
from accounts.models import RevelUser
from common.keys import decode_jwt, signing_key, verification_keys
from events import schema
from events.exceptions import CheckboxRequiredError
from events.models import (
    CheckboxAcceptance,
    CheckboxText,
    DiscountCode,
    Event,
    EventRSVP,
    Ticket,
    TicketTier,
)
from events.schema.checkbox import CheckboxAnswerInput
from events.service import guest as guest_service
from events.service import guest_checkbox_service
from events.service.batch_ticket_service import CartGroup
from events.service.event_manager import EventManager
from events.utils.checkboxes import checkbox_id

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod
EMAIL = "boxes@example.com"

RULES = "I accept the **house rules**."
PHOTOS = "Send me the photos."
STUDENT = "I am a student."
NEWS = "Send me the news."
NEW = "A new box."


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


def _answers(*texts: str, rejected: t.Sequence[str] = ()) -> list[dict[str, t.Any]]:
    return [{"id": str(checkbox_id(text)), "accepted": text not in rejected} for text in (*texts, *rejected)]


def _tier(event: Event, method: str = PM.FREE, boxes: list[dict[str, t.Any]] | None = None) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=f"T-{uuid.uuid4().hex[:8]}",
        price=Decimal("0") if method == PM.FREE else Decimal("20.00"),
        currency="EUR",
        payment_method=method,
        total_quantity=200,
        checkboxes=[_box(STUDENT)] if boxes is None else boxes,
    )


def _set_boxes(obj: Event | TicketTier, boxes: list[dict[str, t.Any]]) -> None:
    type(obj).objects.filter(pk=obj.pk).update(checkboxes=boxes)


def _post(url: str, body: dict[str, t.Any]) -> t.Any:
    return Client().post(url, data=json.dumps(body), content_type="application/json")


@pytest.fixture
def capture(django_capture_on_commit_callbacks: t.Any) -> t.Any:
    return django_capture_on_commit_callbacks


@pytest.fixture
def ticket_mail() -> t.Iterator[mock.Mock]:
    with mock.patch("events.tasks.send_guest_ticket_confirmation.delay") as send:
        yield send


@pytest.fixture
def rsvp_mail() -> t.Iterator[mock.Mock]:
    with mock.patch("events.tasks.send_guest_rsvp_confirmation.delay") as send:
        yield send


@pytest.fixture
def event(guest_event_with_tickets: Event) -> Event:
    """A ticketed guest event with a required and an optional box, whose organizer can sell online."""
    organization = guest_event_with_tickets.organization
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    guest_event_with_tickets.max_tickets_per_user = None
    guest_event_with_tickets.checkboxes = [_box(RULES), _box(PHOTOS, False)]
    guest_event_with_tickets.save()
    return guest_event_with_tickets


@pytest.fixture
def rsvp_event(guest_event: Event) -> Event:
    guest_event.checkboxes = [_box(RULES), _box(PHOTOS, False)]
    guest_event.save()
    return guest_event


def _group(tier: TicketTier, answers: list[dict[str, t.Any]], names: t.Sequence[str] = ("Ann",)) -> dict[str, t.Any]:
    return {"tier_id": str(tier.pk), "tickets": [{"guest_name": n} for n in names], "checkboxes": answers}


def _checkout(
    event: Event,
    groups: list[dict[str, t.Any]],
    answers: list[dict[str, t.Any]],
    capture: t.Any,
    **extra: t.Any,
) -> t.Any:
    url = reverse("api:guest_multi_tier_checkout", kwargs={"event_id": event.pk})
    body = {"email": EMAIL, "first_name": "A", "last_name": "B", "items": groups, "checkboxes": answers, **extra}
    with capture(execute=True):
        return _post(url, body)


def _rsvp(
    event_id: uuid.UUID, answer: str, answers: list[dict[str, t.Any]], capture: t.Any, email: str = EMAIL
) -> t.Any:
    url = reverse("api:guest_rsvp", kwargs={"event_id": event_id, "answer": answer})
    with capture(execute=True):
        return _post(url, {"email": email, "first_name": "A", "last_name": "B", "checkboxes": answers})


def _confirm(token: str) -> t.Any:
    return _post(reverse("api:confirm_guest_action"), {"token": token})


def _without_checkbox_fields(token: str) -> str:
    """Re-sign a token as it looked before the checkboxes: without the new keys."""
    payload = decode_jwt(
        token, verification_keys(), algorithms=[settings.JWT_ALGORITHM], audience=settings.JWT_AUDIENCE
    )
    del payload["checkboxes"], payload["checkbox_answered_at"]
    for group in payload.get("groups", []):
        del group["checkboxes"]
    return create_token(payload, signing_key(), settings.JWT_ALGORITHM)


def _stored(row: CheckboxAcceptance) -> list[tuple[str | None, str, bool, bool]]:
    return [(a["tier_id"], a["text"], a["required"], a["accepted"]) for a in row.answers]


def _assert_nothing_kept(mail: mock.Mock) -> None:
    mail.assert_not_called()
    assert not RevelUser.objects.filter(email=EMAIL).exists()
    assert not Ticket.objects.exists()
    assert not CheckboxAcceptance.objects.exists()
    assert not CheckboxText.objects.exists()


# ---- the request refuses ----


@pytest.mark.parametrize("missing", ["event", "tier"])
@pytest.mark.parametrize("way", [PM.FREE, PM.OFFLINE, PM.AT_THE_DOOR, PM.ONLINE, "full-discount"])
def test_checkout_refuses_a_missing_required_box(
    event: Event, capture: t.Any, ticket_mail: mock.Mock, way: str, missing: str
) -> None:
    extra: dict[str, t.Any] = {}
    tier = _tier(event, PM.ONLINE if way == "full-discount" else way)
    if way == "full-discount":
        DiscountCode.objects.create(
            organization=event.organization,
            code="ALL",
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("100"),
        )
        extra["discount_code"] = "ALL"
    event_answers = [] if missing == "event" else _answers(RULES)
    tier_answers = [] if missing == "tier" else _answers(STUDENT)

    response = _checkout(event, [_group(tier, tier_answers)], event_answers, capture, **extra)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "checkbox_required"
    assert response.json()["checkbox_ids"] == [str(checkbox_id(RULES if missing == "event" else STUDENT))]
    _assert_nothing_kept(ticket_mail)


@pytest.mark.parametrize("scope", ["event", "tier"])
def test_checkout_refuses_a_stale_id_before_the_email(
    event: Event, capture: t.Any, ticket_mail: mock.Mock, scope: str
) -> None:
    tier = _tier(event)
    stale = _answers("An old text.")
    event_answers = _answers(RULES) + (stale if scope == "event" else [])
    tier_answers = _answers(STUDENT) + (stale if scope == "tier" else [])

    response = _checkout(event, [_group(tier, tier_answers)], event_answers, capture)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "checkbox_changed"
    _assert_nothing_kept(ticket_mail)


def test_too_large_cart_keeps_no_text(event: Event, capture: t.Any, ticket_mail: mock.Mock) -> None:
    tiers = [_tier(event), _tier(event)]
    groups = [_group(tier, _answers(STUDENT), [f"{'x' * 140}{i}" for i in range(15)]) for tier in tiers]

    response = _checkout(event, groups, _answers(RULES), capture)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "guest_cart_too_large"
    _assert_nothing_kept(ticket_mail)


# ---- the confirmation stores what the request showed ----


def _edit(obj: Event | TicketTier, edit: str, first: str, optional: str) -> None:
    boxes = {
        "text": [_box(f"{first} (edited)"), _box(optional, False)],
        "removed": [],
        "now-required": [_box(first), _box(optional)],
        "added": [_box(first), _box(optional, False), _box(NEW)],
    }[edit]
    _set_boxes(obj, boxes)


EDITS = ["text", "removed", "now-required", "added"]


@pytest.mark.parametrize("edit", EDITS)
def test_ticket_confirmation_stores_the_boxes_of_the_checkout(
    event: Event, capture: t.Any, ticket_mail: mock.Mock, edit: str
) -> None:
    tier = _tier(event, boxes=[_box(STUDENT), _box(NEWS, False)])
    asked_at = timezone.now().replace(microsecond=0) - datetime.timedelta(minutes=30)
    with freeze_time(asked_at):
        # PHOTOS is sent without a tick, NEWS is not sent.
        response = _checkout(event, [_group(tier, _answers(STUDENT))], _answers(RULES, rejected=[PHOTOS]), capture)
    assert response.status_code == 200, response.content
    assert not CheckboxAcceptance.objects.exists()
    _edit(event, edit, RULES, PHOTOS)
    _edit(tier, edit, STUDENT, NEWS)

    confirmed = _confirm(ticket_mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    row = CheckboxAcceptance.objects.get()
    assert row.answered_at == asked_at
    assert _stored(row) == [
        (None, RULES, True, True),
        (None, PHOTOS, False, False),
        (str(tier.pk), STUDENT, True, True),
    ]
    assert Ticket.objects.get().checkbox_acceptance == row


@pytest.mark.parametrize("edit", EDITS)
def test_rsvp_confirmation_stores_the_boxes_of_the_request(
    rsvp_event: Event, capture: t.Any, rsvp_mail: mock.Mock, edit: str
) -> None:
    asked_at = timezone.now().replace(microsecond=0) - datetime.timedelta(minutes=30)
    with freeze_time(asked_at):
        response = _rsvp(rsvp_event.pk, "yes", _answers(RULES, rejected=[PHOTOS]), capture)
    assert response.status_code == 200, response.content
    _edit(rsvp_event, edit, RULES, PHOTOS)

    confirmed = _confirm(rsvp_mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    row = CheckboxAcceptance.objects.get()
    assert (row.rsvp, row.event, row.answered_at) == (EventRSVP.objects.get(), rsvp_event, asked_at)
    assert _stored(row) == [(None, RULES, True, True), (None, PHOTOS, False, False)]


@pytest.mark.parametrize("kind", ["ticket", "rsvp"])
def test_box_added_after_a_request_without_boxes_does_not_block(
    guest_event_with_tickets: Event,
    guest_event: Event,
    capture: t.Any,
    ticket_mail: mock.Mock,
    rsvp_mail: mock.Mock,
    kind: str,
) -> None:
    """Nothing was asked at the request: that is an answer too, and not a token from before the checkboxes."""
    if kind == "ticket":
        event, mail = guest_event_with_tickets, ticket_mail
        response = _checkout(event, [_group(_tier(event, boxes=[]), [])], [], capture)
    else:
        event, mail = guest_event, rsvp_mail
        response = _rsvp(event.pk, "yes", [], capture)
    assert response.status_code == 200, response.content
    _set_boxes(event, [_box(NEW)])

    confirmed = _confirm(mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    assert (Ticket if kind == "ticket" else EventRSVP).objects.filter(event=event).count() == 1
    assert not CheckboxAcceptance.objects.exists()


def test_edit_right_after_the_signal_does_not_change_what_is_stored(
    event: Event, capture: t.Any, ticket_mail: mock.Mock
) -> None:
    """The entries of the locked check travel with the signal: the rolled-back locks are not replaced by a read."""
    tier = _tier(event)
    respond = guest_service._email_confirmation_response

    def edit_then_respond(*args: t.Any, **kwargs: t.Any) -> schema.GuestCheckoutResponseSchema:
        _set_boxes(event, [_box(NEW)])
        _set_boxes(tier, [_box(NEW)])
        for obj in (args[1], args[2][0].tier):
            obj.refresh_from_db()
        return respond(*args, **kwargs)

    with mock.patch.object(guest_service, "_email_confirmation_response", side_effect=edit_then_respond) as patched:
        response = _checkout(event, [_group(tier, _answers(STUDENT))], _answers(RULES), capture)
    assert response.status_code == 200, response.content
    patched.assert_called_once()

    confirmed = _confirm(ticket_mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    assert [a["text"] for a in CheckboxAcceptance.objects.get().answers] == [RULES, STUDENT]


@pytest.mark.parametrize("size", [1, 3])
def test_multi_tier_confirmation(event: Event, capture: t.Any, ticket_mail: mock.Mock, size: int) -> None:
    tiers = [_tier(event, boxes=[_box(f"Tier box {i}.")]) for i in range(size)]
    groups = [_group(tier, _answers(f"Tier box {i}."), ["Ann", "Bob"]) for i, tier in enumerate(tiers)]
    assert _checkout(event, groups, _answers(RULES), capture).status_code == 200
    TicketTier.objects.filter(pk=tiers[0].pk).update(name="Renamed")

    with CaptureQueriesContext(connection) as queries:
        confirmed = _confirm(ticket_mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    assert len([q for q in queries.captured_queries if 'FROM "events_checkboxtext"' in q["sql"]]) == 1
    row = CheckboxAcceptance.objects.get()
    names = ["Renamed", *(tier.name for tier in tiers[1:])]
    assert [(a["scope"], a["tier_id"], a["tier_name"], a["text"]) for a in row.answers] == [
        ("event", None, "", RULES),
        *[("tier", str(tier.pk), name, f"Tier box {i}.") for i, (tier, name) in enumerate(zip(tiers, names))],
    ]
    assert {a["event_id"] for a in row.answers} == {str(event.pk)}
    assert [ticket.checkbox_acceptance for ticket in Ticket.objects.all()] == [row] * (2 * size)


def test_second_click_is_refused(event: Event, capture: t.Any, ticket_mail: mock.Mock) -> None:
    tier = _tier(event)
    _checkout(event, [_group(tier, _answers(STUDENT))], _answers(RULES), capture)
    token = ticket_mail.call_args[0][1]
    assert _confirm(token).status_code == 200

    assert _confirm(token).status_code == 401

    assert CheckboxAcceptance.objects.count() == 1
    assert Ticket.objects.count() == 1


def test_paid_online_guest_stores_at_once(event: Event, capture: t.Any, ticket_mail: mock.Mock) -> None:
    tier = _tier(event, PM.ONLINE)

    response = _checkout(event, [_group(tier, _answers(STUDENT))], _answers(RULES), capture)

    assert response.status_code == 200, response.content
    assert response.json()["requires_payment"] is True
    row = CheckboxAcceptance.objects.get()
    assert _stored(row) == [(None, RULES, True, True), (str(tier.pk), STUDENT, True, True)]
    assert Ticket.objects.get().checkbox_acceptance == row
    ticket_mail.assert_not_called()


# ---- tokens from before the checkboxes ----


def _old_token(shape: str, user: RevelUser, event: Event, tier: TicketTier | None) -> str:
    if tier is None:
        return _without_checkbox_fields(guest_service.create_guest_rsvp_token(user, event.pk, "yes"))
    items = [schema.TicketPurchaseItem(guest_name="Ann")]
    if shape == "v1":
        token = guest_service.create_guest_ticket_token(user, event.pk, tier.pk, items)
    else:
        token = guest_service.create_guest_ticket_token(user, event.pk, groups=[CartGroup(tier=tier, items=items)])
    return _without_checkbox_fields(token)


@pytest.mark.parametrize("box", ["none", "optional", "event", "tier"])
@pytest.mark.parametrize("shape", ["v1", "v2"])
def test_old_ticket_token(event: Event, existing_guest_user: RevelUser, shape: str, box: str) -> None:
    _set_boxes(event, [_box(RULES, box == "event")] if box in ("optional", "event") else [])
    tier = _tier(event, boxes=[_box(STUDENT)] if box == "tier" else [])

    response = _confirm(_old_token(shape, existing_guest_user, event, tier))

    if box in ("event", "tier"):
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "checkbox_required"
        assert not Ticket.objects.exists()
    else:
        assert response.status_code == 200, response.content
        assert Ticket.objects.get().checkbox_acceptance is None
    assert not CheckboxAcceptance.objects.exists()


@pytest.mark.parametrize("required", [False, True])
def test_old_rsvp_token(guest_event: Event, existing_guest_user: RevelUser, required: bool) -> None:
    _set_boxes(guest_event, [_box(RULES, required)])

    response = _confirm(_old_token("rsvp", existing_guest_user, guest_event, None))

    assert response.status_code == (400 if required else 200), response.content
    assert EventRSVP.objects.exists() is not required
    assert not CheckboxAcceptance.objects.exists()


# ---- the RSVP request ----


def test_rsvp_yes_refusal_does_not_show_who_said_yes(
    rsvp_event: Event, existing_guest_user: RevelUser, capture: t.Any, rsvp_mail: mock.Mock
) -> None:
    EventRSVP.objects.create(event=rsvp_event, user=existing_guest_user, status=EventRSVP.RsvpStatus.YES)

    known = _rsvp(rsvp_event.pk, "yes", [], capture, email=existing_guest_user.email)
    unknown = _rsvp(rsvp_event.pk, "yes", [], capture)

    assert known.status_code == unknown.status_code == 400, known.content
    assert known.json() == unknown.json()
    assert known.json()["code"] == "checkbox_required"
    rsvp_mail.assert_not_called()
    assert not RevelUser.objects.filter(email=EMAIL).exists()
    assert not CheckboxText.objects.exists()


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize(
    "answers",
    [[], _answers("An old text."), _answers(RULES, RULES)],
    ids=["missing", "unknown", "duplicate"],
)
def test_rsvp_no_and_maybe_ignore_the_answers(
    rsvp_event: Event,
    capture: t.Any,
    rsvp_mail: mock.Mock,
    answer: str,
    answers: list[dict[str, t.Any]],
) -> None:
    response = _rsvp(rsvp_event.pk, answer, answers, capture)
    unreachable = _rsvp(uuid.uuid4(), answer, answers, capture)

    assert response.status_code == unreachable.status_code == 200, response.content
    assert response.json() == unreachable.json()

    confirmed = _confirm(rsvp_mail.call_args[0][1])

    assert confirmed.status_code == 200, confirmed.content
    assert EventRSVP.objects.get().status == answer
    assert not CheckboxAcceptance.objects.exists()
    assert not CheckboxText.objects.exists()


# ---- EventManager.rsvp with the answers of this request ----


def test_rsvp_checks_the_locked_row_and_stores_the_answers(rsvp_event: Event, existing_guest_user: RevelUser) -> None:
    # No capacity limit: with one, the capacity check reads the event again and hides where the boxes come from.
    Event.objects.filter(pk=rsvp_event.pk).update(max_attendees=0)
    rsvp_event.refresh_from_db()
    manager = EventManager(existing_guest_user, rsvp_event)
    _set_boxes(rsvp_event, [_box(NEW)])  # an edit that the loaded instance does not have

    with pytest.raises(CheckboxRequiredError):
        manager.rsvp(EventRSVP.RsvpStatus.YES)
    assert not EventRSVP.objects.exists()

    rsvp = manager.rsvp(
        EventRSVP.RsvpStatus.YES, checkbox_answers=[CheckboxAnswerInput(id=checkbox_id(NEW), accepted=True)]
    )

    row = CheckboxAcceptance.objects.get()
    assert (row.rsvp, row.user) == (rsvp, existing_guest_user)
    assert _stored(row) == [(None, NEW, True, True)]


# ---- the stored texts ----


def test_texts_are_inserted_once_each_and_in_id_order() -> None:
    """Two checkouts with the same new texts must take the unique index entries in the same order."""
    texts = sorted([RULES, PHOTOS, STUDENT, NEWS], key=checkbox_id, reverse=True)
    stored = [{"tier_id": None, "text": text, "required": True, "accepted": True} for text in [*texts, texts[0]]]

    with mock.patch.object(CheckboxText.objects, "bulk_create", wraps=CheckboxText.objects.bulk_create) as insert:
        guest_checkbox_service.store_shown_texts(t.cast(t.Any, stored))
        guest_checkbox_service.store_shown_texts(t.cast(t.Any, stored))  # already there: no error

    ids = [row.id for row in insert.call_args_list[0].args[0]]
    assert ids == sorted(checkbox_id(text) for text in texts)
    assert CheckboxText.objects.count() == 4
