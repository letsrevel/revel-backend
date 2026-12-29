"""The answers to the event checkboxes at the RSVP with an account (#2071)."""

import json
import typing as t
import uuid

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import CheckboxAcceptance, Event, EventRSVP
from events.utils.checkboxes import checkbox_id

pytestmark = pytest.mark.django_db

RULES = "I accept the **house rules**."
PHOTOS = "Send me the photos."
NEW = "A new box."


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


def _answers(**ticks: bool) -> list[dict[str, t.Any]]:
    texts = {"rules": RULES, "photos": PHOTOS, "new": NEW}
    return [{"id": str(checkbox_id(texts[name])), "accepted": tick} for name, tick in ticks.items()]


@pytest.fixture
def event(public_event: Event) -> Event:
    public_event.requires_ticket = False
    public_event.accept_rsvp_notes = True
    public_event.checkboxes = [_box(RULES), _box(PHOTOS, False)]
    public_event.save()
    return public_event


@pytest.fixture
def guest(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory()


def _rsvp(
    event: Event, user: RevelUser, answer: str, answers: list[dict[str, t.Any]] | None = None, note: str = ""
) -> t.Any:
    token = RefreshToken.for_user(user).access_token  # type: ignore[attr-defined]
    url = reverse("api:rsvp_event", kwargs={"event_id": event.pk, "answer": answer})
    body: dict[str, t.Any] = {"note": note}
    if answers is not None:
        body["checkboxes"] = answers
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}").post(
        url, data=json.dumps(body), content_type="application/json"
    )


def _set_boxes(event: Event, *boxes: dict[str, t.Any]) -> None:
    Event.objects.filter(pk=event.pk).update(checkboxes=list(boxes))


@pytest.mark.parametrize(
    "answers,status,code",
    [
        (None, 400, "checkbox_required"),
        (_answers(rules=False), 400, "checkbox_required"),
        ([*_answers(rules=True), *_answers(rules=True)], 400, "checkbox_duplicate"),
        ([*_answers(rules=True), {"id": str(uuid.uuid4()), "accepted": True}], 409, "checkbox_changed"),
    ],
    ids=["missing", "not-accepted", "duplicate", "unknown"],
)
def test_yes_is_refused(
    event: Event, guest: RevelUser, answers: list[dict[str, t.Any]] | None, status: int, code: str
) -> None:
    response = _rsvp(event, guest, "yes", answers)

    assert response.status_code == status, response.content
    assert response.json()["code"] == code
    assert not EventRSVP.objects.exists()
    assert not CheckboxAcceptance.objects.exists()


def test_yes_stores_the_answers(event: Event, guest: RevelUser) -> None:
    response = _rsvp(event, guest, "yes", _answers(rules=True, photos=False))

    assert response.status_code == 200, response.content
    row = CheckboxAcceptance.objects.get()
    assert (row.user, row.event, row.rsvp) == (guest, event, EventRSVP.objects.get())
    assert [(a["text"], a["required"], a["accepted"]) for a in row.answers] == [
        (RULES, True, True),
        (PHOTOS, False, False),
    ]


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize("answers", [None, _answers(new=True), _answers(rules=True)], ids=["none", "unknown", "valid"])
def test_no_and_maybe_are_never_asked(
    event: Event, guest: RevelUser, answer: str, answers: list[dict[str, t.Any]] | None
) -> None:
    response = _rsvp(event, guest, answer, answers)

    assert response.status_code == 200, response.content
    assert not CheckboxAcceptance.objects.exists()


def test_empty_body_is_a_yes_without_answers(event: Event, guest: RevelUser) -> None:
    _set_boxes(event, _box(PHOTOS, False))
    token = RefreshToken.for_user(guest).access_token  # type: ignore[attr-defined]
    url = reverse("api:rsvp_event", kwargs={"event_id": event.pk, "answer": "yes"})

    response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").post(url, content_type="application/json")

    assert response.status_code == 200, response.content
    assert not CheckboxAcceptance.objects.exists()


# ---- a repeated "yes" ----


def test_note_edit_needs_no_answers(event: Event, guest: RevelUser) -> None:
    assert _rsvp(event, guest, "yes", _answers(rules=True)).status_code == 200

    response = _rsvp(event, guest, "yes", note="I come late")

    assert response.status_code == 200, response.content
    assert EventRSVP.objects.get().note == "I come late"
    assert CheckboxAcceptance.objects.count() == 1


@pytest.mark.parametrize(
    "boxes,asked",
    [
        ([_box(f"{RULES} (edited)")], f"{RULES} (edited)"),
        ([_box(RULES), _box(NEW)], NEW),
        ([_box(RULES), _box(PHOTOS)], PHOTOS),  # it was optional, and it was refused
    ],
    ids=["edited", "added", "now-required"],
)
def test_repeated_yes_is_asked_for_what_was_not_accepted(
    event: Event, guest: RevelUser, boxes: list[dict[str, t.Any]], asked: str
) -> None:
    assert _rsvp(event, guest, "yes", _answers(rules=True, photos=False)).status_code == 200
    _set_boxes(event, *boxes)

    response = _rsvp(event, guest, "yes", note="I come late")

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "checkbox_required"
    assert str(checkbox_id(asked)) in response.json()["checkbox_ids"]
    assert EventRSVP.objects.get().note == ""


def test_repeated_yes_with_answers_is_checked_and_stored(event: Event, guest: RevelUser) -> None:
    """Sent answers always count: a refusal is not hidden by the earlier acceptance."""
    assert _rsvp(event, guest, "yes", _answers(rules=True)).status_code == 200
    assert _rsvp(event, guest, "yes", _answers(rules=False)).status_code == 400
    assert CheckboxAcceptance.objects.count() == 1

    assert _rsvp(event, guest, "yes", _answers(rules=True, photos=True)).status_code == 200

    assert CheckboxAcceptance.objects.count() == 2
    assert len(CheckboxAcceptance.objects.order_by("-answered_at")[0].answers) == 2


def test_only_the_newest_answers_count(event: Event, guest: RevelUser) -> None:
    _set_boxes(event, _box(PHOTOS, False))
    assert _rsvp(event, guest, "yes", _answers(photos=True)).status_code == 200
    assert _rsvp(event, guest, "yes", _answers(photos=False)).status_code == 200
    _set_boxes(event, _box(PHOTOS))

    assert _rsvp(event, guest, "yes").status_code == 400


def test_yes_after_a_no_is_asked_again(event: Event, guest: RevelUser) -> None:
    assert _rsvp(event, guest, "yes", _answers(rules=True)).status_code == 200
    assert _rsvp(event, guest, "no").status_code == 200
    assert CheckboxAcceptance.objects.count() == 1  # the old answers stay

    assert _rsvp(event, guest, "yes").status_code == 400
    assert EventRSVP.objects.get().status == EventRSVP.RsvpStatus.NO
    assert _rsvp(event, guest, "yes", _answers(rules=True)).status_code == 200
    assert CheckboxAcceptance.objects.count() == 2


def test_answers_of_another_person_do_not_count(
    event: Event, guest: RevelUser, revel_user_factory: RevelUserFactory
) -> None:
    assert _rsvp(event, revel_user_factory(), "yes", _answers(rules=True)).status_code == 200
    EventRSVP.objects.create(event=event, user=guest, status=EventRSVP.RsvpStatus.YES)  # for example by staff

    assert _rsvp(event, guest, "yes").status_code == 400


def test_event_without_required_boxes_reads_no_answers(event: Event, guest: RevelUser) -> None:
    _set_boxes(event, _box(PHOTOS, False))
    assert _rsvp(event, guest, "yes").status_code == 200

    with CaptureQueriesContext(connection) as queries:
        assert _rsvp(event, guest, "yes").status_code == 200

    assert not [q for q in queries.captured_queries if "events_checkboxacceptance" in q["sql"]]
