"""Guest RSVP and guest checkout at a screened event: the request and the click on the email link (#2118).

The request gets the same answer whatever answers are stored for the address. The click applies the
questionnaire rules. The stored answers are written directly, as start state.
"""

import re
import typing as t
from datetime import timedelta

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    TIER_KINDS,
    act,
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    confirm_from_email,
    guest_buy,
    guest_details,
    guest_rsvp,
    places,
    rsvp,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import (
    Event,
    EventQuestionnaireSubmission,
    OrganizationQuestionnaire,
    Payment,
    Ticket,
    TicketTier,
)
from events.tests.cart_helpers import to_cart
from notifications.models import Notification
from questionnaires.models import QuestionnaireEvaluation, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

UNKNOWN = "unknown@example.com"
KNOWN = "known@example.com"

PATHS = ("rsvp", "free", "online")
STATES = ("none", "pending", "approved", "rejected_cooldown", "attempts_used_up", "stale_approval")

#: What the click answers for each state that does not let the person in: reason code and next step.
CLICK_REFUSALS: dict[str, tuple[str, str | None]] = {
    "none": ("questionnaire_missing", "complete_questionnaire"),
    "pending": ("questionnaire_pending_review", "wait_for_questionnaire_evaluation"),
    "rejected_cooldown": ("questionnaire_failed", "wait_to_retake_questionnaire"),
    "attempts_used_up": ("questionnaire_failed", None),
    "stale_approval": ("questionnaire_missing", "complete_questionnaire"),
}


class Screened(t.NamedTuple):
    """A screened event and the tier of the path (none for an RSVP event)."""

    event: Event
    tier: TicketTier | None
    screening: OrganizationQuestionnaire


def _screened(organizer: Organizer, path: str, *, switch: bool, **questionnaire: t.Any) -> Screened:
    fields: dict[str, t.Any] = {"can_attend_without_login": True, "accept_guest_questionnaires": switch}
    if path != "rsvp":
        fields["requires_ticket"] = True
    if path == "online":
        organizer.take_online_payments()
    event = organizer.event(**fields)
    tier = None if path == "rsvp" else organizer.tier(event, **TIER_KINDS[path])
    screening = organizer.questionnaire(
        event, **{"max_attempts": 2, "can_retake_after": "P1D", "max_submission_age": "P1D", **questionnaire}
    )
    return Screened(event, tier, screening)


def _guest(email: str) -> RevelUser:
    return RevelUser.objects.create_user(
        username=email, email=email, first_name="Gwen", last_name="Guestwright", guest=True
    )


def _answered(user: RevelUser, event: Event, screening: OrganizationQuestionnaire, verdict: str | None) -> None:
    submission = QuestionnaireSubmission.objects.create(
        questionnaire=screening.questionnaire, user=user, status="ready"
    )
    EventQuestionnaireSubmission.objects.create(
        event=event,
        user=user,
        questionnaire=screening.questionnaire,
        submission=submission,
        questionnaire_type=screening.questionnaire_type,
    )
    if verdict:
        QuestionnaireEvaluation.objects.create(submission=submission, status=verdict)


def _store(state: str, user: RevelUser, event: Event, screening: OrganizationQuestionnaire) -> None:
    approved = QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
    rejected = QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED
    if state == "pending":
        _answered(user, event, screening, None)
    elif state in ("approved", "stale_approval"):
        _answered(user, event, screening, approved)
    elif state == "rejected_cooldown":
        _answered(user, event, screening, rejected)
    elif state == "attempts_used_up":
        _answered(user, event, screening, rejected)
        _answered(user, event, screening, rejected)
    if state == "stale_approval":
        QuestionnaireEvaluation.objects.filter(submission__user=user).update(
            updated_at=timezone.now() - timedelta(days=2)
        )


def _request(path: str, email: str, screened: Screened, *, link: str | None = None) -> t.Any:
    if screened.tier is None:
        return guest_rsvp(email, screened.event, link=link)
    return guest_buy(email, screened.tier, link=link)


def _what_happened(path: str, email: str, screened: Screened) -> tuple[t.Any, ...]:
    """The response, the mails and the new notifications of one request."""
    mails, notifications = len(mail.outbox), Notification.objects.count()
    response = _request(path, email, screened)
    sent = [
        (message.subject, re.sub(r"token=[^\s&\"<]+", "token=", str(message.body)).replace(email, "ADDRESS"))
        for message in mail.outbox[mails:]
    ]
    return response.status_code, response.json(), sent, Notification.objects.count() - notifications


@pytest.mark.parametrize("deadline_passed", [False, True], ids=["before_deadline", "after_deadline"])
@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("state", STATES)
def test_the_request_answers_every_stored_state_like_an_unknown_address(
    organizer: Organizer, state: str, path: str, switch: bool, deadline_passed: bool
) -> None:
    """Status, body and mail are those of an address that Revel does not know."""
    screened = _screened(organizer, path, switch=switch)
    _store(state, _guest(KNOWN), screened.event, screened.screening)
    if deadline_passed:
        Event.objects.filter(pk=screened.event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))

    unknown = _what_happened(path, UNKNOWN, screened)
    known = _what_happened(path, KNOWN, screened)

    assert known == unknown
    accepted = switch and path != "online"
    assert unknown[0] == (200 if accepted else 400), unknown[1]
    if not accepted:
        expected = "application_deadline_passed" if deadline_passed else "questionnaire_missing"
        assert unknown[1]["reason_code"] == expected
    assert_no_place(KNOWN, screened.event)
    assert not Ticket.objects.exists()
    assert not Payment.objects.exists()


@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize("path", PATHS)
def test_the_request_does_not_read_more_for_stored_answers(organizer: Organizer, path: str, switch: bool) -> None:
    """A guest with an approval costs the same number of queries as a guest without answers."""
    screened = _screened(organizer, path, switch=switch)
    _guest(UNKNOWN)
    _store("approved", _guest(KNOWN), screened.event, screened.screening)
    _request(path, "warm-up@example.com", screened)

    counts = []
    for email in (UNKNOWN, KNOWN):
        with CaptureQueriesContext(connection) as queries:
            _request(path, email, screened)
        counts.append(len(queries))

    assert counts[0] == counts[1]


@pytest.mark.parametrize("path", ["rsvp", "free"])
def test_the_click_lets_an_approved_guest_in(organizer: Organizer, path: str) -> None:
    screened = _screened(organizer, path, switch=True)
    _store("approved", _guest(KNOWN), screened.event, screened.screening)

    assert_accepted(_request(path, KNOWN, screened))
    assert_accepted(confirm_from_email(KNOWN))

    if path == "rsvp":
        assert places(KNOWN, screened.event) == (0, 1)
    else:
        assert_active_tickets(KNOWN, screened.event)


@pytest.mark.parametrize("path", ["rsvp", "free"])
@pytest.mark.parametrize("state", CLICK_REFUSALS)
def test_the_click_applies_the_questionnaire_rules(organizer: Organizer, state: str, path: str) -> None:
    """The refusal is the one of the rules, and it saves nothing."""
    screened = _screened(organizer, path, switch=True)
    _store(state, _guest(KNOWN), screened.event, screened.screening)
    stored = QuestionnaireSubmission.objects.count()

    assert_accepted(_request(path, KNOWN, screened))
    assert_refused(confirm_from_email(KNOWN), *CLICK_REFUSALS[state])

    assert_no_place(KNOWN, screened.event)
    assert QuestionnaireSubmission.objects.count() == stored


@pytest.mark.parametrize("path", ["rsvp", "free"])
def test_an_approval_from_another_event_passes_at_the_click(organizer: Organizer, path: str) -> None:
    """A questionnaire that is not per event counts on every event that asks it."""
    screened = _screened(organizer, path, switch=True, max_submission_age=None)
    assert screened.screening.per_event is False
    elsewhere = organizer.event()
    _store("approved", _guest(KNOWN), elsewhere, screened.screening)

    assert_accepted(_request(path, KNOWN, screened))
    assert_accepted(confirm_from_email(KNOWN))

    assert places(KNOWN, screened.event) != (0, 0)


@pytest.mark.parametrize("switch", [True, False], ids=["switch_on", "switch_off"])
@pytest.mark.parametrize("path", PATHS)
def test_an_invitation_that_waives_the_questionnaire_works_for_a_guest(
    organizer: Organizer, path: str, switch: bool
) -> None:
    screened = _screened(organizer, path, switch=switch)
    link = organizer.link(screened.event, waives_questionnaire=True)

    body = assert_accepted(_request(path, KNOWN, screened, link=link))

    if path == "online":
        assert body["requires_payment"] is True
    else:
        assert_accepted(confirm_from_email(KNOWN))
        assert places(KNOWN, screened.event) != (0, 0)


def test_a_cart_with_any_online_tier_counts_as_online(organizer: Organizer) -> None:
    """The cart shape is checked later, so one online tier is enough."""
    screened = _screened(organizer, "online", switch=True)
    assert screened.tier is not None
    free = organizer.tier(screened.event, name="Free entry")
    cart = to_cart(free, {**guest_details(KNOWN), "tickets": [{"guest_name": "Holder"}]})
    cart["items"] += to_cart(screened.tier, {"tickets": [{"guest_name": "Holder"}]})["items"]

    response = act(None, "POST", "guest_multi_tier_checkout", cart, event_id=screened.event.pk)

    assert_refused(response, "questionnaire_missing", "complete_questionnaire")


def test_a_signed_in_person_is_checked_at_once(organizer: Organizer) -> None:
    """The guest switch changes nothing for a person with an account."""
    screened = _screened(organizer, "rsvp", switch=True)

    assert_refused(rsvp(person("member"), screened.event), "questionnaire_missing", "complete_questionnaire")


@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_a_no_or_maybe_sends_a_link_only_when_it_can_be_saved(
    organizer: Organizer, answer: t.Literal["no", "maybe"]
) -> None:
    """The response is the same for every address, and only a guest whose answer can be saved gets the email."""
    screened = _screened(organizer, "rsvp", switch=True)
    _store("approved", _guest(KNOWN), screened.event, screened.screening)

    unknown = guest_rsvp(UNKNOWN, screened.event, answer)
    known = guest_rsvp(KNOWN, screened.event, answer)

    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert known.status_code == 200
    assert [message.to for message in mail.outbox] == [[KNOWN]]
