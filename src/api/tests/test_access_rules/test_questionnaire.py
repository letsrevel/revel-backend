"""The screening questionnaire: who must answer, who has to wait, and how attempts are counted."""

import base64
import typing as t
from datetime import datetime, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import (
    TIER_KINDS,
    act,
    assert_accepted,
    assert_active_tickets,
    assert_guest_left_no_trace,
    assert_no_place,
    assert_refused,
    buy,
    buy_to_the_end,
    cart_fields,
    confirm_from_email,
    guest_buy,
    guest_rsvp,
    places,
    review,
    rsvp,
    status_of,
    submit,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person
from events.models import Event, OrganizationQuestionnaire
from events.tests.access_helpers import client_for
from questionnaires.models import QuestionnaireSubmission

pytestmark = pytest.mark.django_db

_PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhWpV9QAAAABJRU5ErkJggg=="
)


def _answer_and_approve(holder: RevelUser, event: Event, screening: OrganizationQuestionnaire) -> None:
    assert_accepted(submit(holder, event, screening))
    review(screening, holder, "approved")


def _answer_and_reject(holder: RevelUser, event: Event, screening: OrganizationQuestionnaire) -> None:
    assert_accepted(submit(holder, event, screening))
    review(screening, holder, "rejected")


def _assert_submit_refused(response: t.Any, message: str) -> None:
    assert response.status_code == 400, response.content
    assert message in response.json()["detail"]


@pytest.mark.parametrize("kind", TIER_KINDS)
def test_a14_checkout_needs_the_questionnaire_for_each_tier_kind(organizer: Organizer, kind: str) -> None:
    """No tier kind gives a ticket before the questionnaire is answered."""
    organizer.take_online_payments()
    event = organizer.event(requires_ticket=True)
    tier = organizer.tier(event, **TIER_KINDS[kind])
    screening = organizer.questionnaire(event)
    ana, ben = person("ana"), person("ben")
    _answer_and_approve(ben, event, screening)

    assert_refused(buy(ana, tier, **cart_fields(kind)), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(ana, event)

    buy_to_the_end(ben, tier, kind)


def test_a15_answers_in_review_block_rsvp_checkout_and_a_second_submit(organizer: Organizer) -> None:
    """While staff have not decided, the person can only wait."""
    party = organizer.event()
    show = organizer.event(requires_ticket=True)
    tier = organizer.tier(show)
    screening = organizer.questionnaire(party, show, max_attempts=2)
    ana, ben = person("ana"), person("ben")
    assert_accepted(submit(ana, party, screening))
    _answer_and_approve(ben, party, screening)

    step = "wait_for_questionnaire_evaluation"
    assert_refused(rsvp(ana, party), "questionnaire_pending_review", step)
    assert_refused(buy(ana, tier), "questionnaire_pending_review", step)
    for event in (party, show):
        _assert_submit_refused(submit(ana, event, screening), "pending evaluation")
    assert_no_place(ana, party)
    assert_no_place(ana, show)

    assert_accepted(rsvp(ben, party))
    assert places(ben, party) == (0, 1)
    assert_accepted(buy(ben, tier))
    assert_active_tickets(ben, show)
    assert_accepted(submit(person("cleo"), party, screening))


@pytest.mark.parametrize("attempts", [1, 2])
def test_a16_a_rejection_with_no_attempt_left_is_final(organizer: Organizer, attempts: int) -> None:
    """Without an attempt left, submit and RSVP are refused; with one left, the person can try again."""
    event = organizer.event()
    screening = organizer.questionnaire(event, max_attempts=attempts)
    ana = person("ana")
    _answer_and_reject(ana, event, screening)

    if attempts == 1:
        _assert_submit_refused(submit(ana, event, screening), "maximum number of attempts")
        assert_refused(rsvp(ana, event), "questionnaire_failed")
        assert_no_place(ana, event)
    else:
        _answer_and_approve(ana, event, screening)
        assert_accepted(rsvp(ana, event))
        assert places(ana, event) == (0, 1)


def _rejected_at_one_of_two_events(
    organizer: Organizer, *, per_event: bool
) -> tuple[Event, Event, OrganizationQuestionnaire, RevelUser]:
    first, second = organizer.event(), organizer.event()
    screening = organizer.questionnaire(first, second, per_event=per_event)
    ana = person("ana")
    _answer_and_reject(ana, first, screening)
    return first, second, screening, ana


def test_a17_events_share_one_set_of_attempts(organizer: Organizer) -> None:
    """A shared questionnaire that is used up through one event is used up through the other one."""
    _, second, screening, ana = _rejected_at_one_of_two_events(organizer, per_event=False)

    _assert_submit_refused(submit(ana, second, screening), "maximum number of attempts")
    assert_refused(rsvp(ana, second), "questionnaire_failed")
    assert_no_place(ana, second)

    _answer_and_approve(person("ben"), second, screening)


def test_a103_each_event_has_its_own_attempts(organizer: Organizer) -> None:
    """A questionnaire that is asked for each event counts the attempts for each event."""
    first, second, screening, ana = _rejected_at_one_of_two_events(organizer, per_event=True)

    _answer_and_approve(ana, second, screening)
    assert_accepted(rsvp(ana, second))
    assert places(ana, second) == (0, 1)

    _assert_submit_refused(submit(ana, first, screening), "maximum number of attempts")
    assert_refused(rsvp(ana, first), "questionnaire_failed")
    assert_no_place(ana, first)


@pytest.mark.parametrize("through", ["same_event", "other_event"])
def test_a18_a_waiting_period_names_the_date_of_the_next_attempt(organizer: Organizer, through: str) -> None:
    """During the waiting period RSVP is refused with the date; after it the person can answer again."""
    first, second = organizer.event(), organizer.event()
    screening = organizer.questionnaire(first, second, max_attempts=0, can_retake_after="P1D")
    ana = person("ana")
    _answer_and_reject(ana, first, screening)
    event = first if through == "same_event" else second
    answers = QuestionnaireSubmission.objects.filter(user=ana)

    response = rsvp(ana, event)
    assert response.status_code == 400, response.content
    body = response.json()
    assert (body["allowed"], body["next_step"]) == (False, "wait_to_retake_questionnaire")
    assert datetime.fromisoformat(body["retry_on"]) == answers.get().submitted_at + timedelta(days=1)  # type: ignore[operator]
    assert_no_place(ana, event)

    answers.update(submitted_at=timezone.now() - timedelta(days=2))
    assert_refused(rsvp(ana, event), "questionnaire_missing", "complete_questionnaire")
    _answer_and_approve(ana, event, screening)
    assert_accepted(rsvp(ana, event))
    assert places(ana, event) == (0, 1)


def test_a19_a_paused_member_is_no_longer_exempt(organizer: Organizer) -> None:
    """An active member skips a 'members exempt' questionnaire; a paused member must answer it."""
    first, second = organizer.event(), organizer.event()
    screening = organizer.questionnaire(first, second, members_exempt=True)
    ana = person("ana")
    organizer.add_member(ana)

    assert_accepted(rsvp(ana, first))
    assert places(ana, first) == (0, 1)

    organizer.set_member(ana, status="paused")
    assert_refused(rsvp(ana, second), "questionnaire_missing", "complete_questionnaire")
    assert_no_place(ana, second)

    _answer_and_approve(ana, second, screening)
    assert_accepted(rsvp(ana, second))
    assert places(ana, second) == (0, 1)


_GUEST_RULES = {
    "questionnaire": ("questionnaire_missing", "complete_questionnaire"),
    "full_profile": ("requires_full_profile", "complete_profile"),
}


def _guest_event(organizer: Organizer, rule: str | None, **fields: t.Any) -> Event:
    event = organizer.event(can_attend_without_login=True, requires_full_profile=rule == "full_profile", **fields)
    if rule == "questionnaire":
        organizer.questionnaire(event)
    return event


@pytest.mark.parametrize("rule", _GUEST_RULES)
def test_a20_a_guest_cannot_rsvp_past_a_rule_that_needs_an_account(organizer: Organizer, rule: str) -> None:
    """A guest is refused, nothing is saved and no mail goes out."""
    gated, plain = _guest_event(organizer, rule), _guest_event(organizer, None)

    assert_refused(guest_rsvp("gwen@example.com", gated), *_GUEST_RULES[rule])
    assert_guest_left_no_trace("gwen@example.com", gated)

    assert_accepted(guest_rsvp("gabe@example.com", plain))
    assert_accepted(confirm_from_email("gabe@example.com"))
    assert places("gabe@example.com", plain) == (0, 1)


@pytest.mark.parametrize("rule", _GUEST_RULES)
def test_a20_a_guest_cannot_check_out_past_a_rule_that_needs_an_account(organizer: Organizer, rule: str) -> None:
    """A guest checkout is refused, nothing is saved and no mail goes out."""
    gated = _guest_event(organizer, rule, requires_ticket=True)
    plain = _guest_event(organizer, None, requires_ticket=True)
    gated_tier, plain_tier = organizer.tier(gated), organizer.tier(plain)

    assert_refused(guest_buy("gwen@example.com", gated_tier), *_GUEST_RULES[rule])
    assert_guest_left_no_trace("gwen@example.com", gated)

    assert_accepted(guest_buy("gabe@example.com", plain_tier))
    assert_accepted(confirm_from_email("gabe@example.com"))
    assert_active_tickets("gabe@example.com", plain)


def test_a20_the_questionnaire_cannot_be_submitted_without_an_account(organizer: Organizer) -> None:
    """Submitting needs a signed-in person."""
    event = _guest_event(organizer, None)
    screening = organizer.questionnaire(event)

    assert submit(None, event, screening).status_code == 401
    assert not QuestionnaireSubmission.objects.filter(questionnaire=screening.questionnaire).exists()

    assert_accepted(submit(person("ana"), event, screening))


@pytest.mark.parametrize("step", ["rsvp", "checkout"])
def test_a47_a_full_profile_event_names_the_missing_fields(organizer: Organizer, step: str) -> None:
    """The refusal names what is missing; with a completed profile the person is accepted."""
    event = organizer.event(requires_full_profile=True, requires_ticket=step == "checkout")
    tier = organizer.tier(event) if step == "checkout" else None
    ana = person("ana", first_name="", last_name="")

    def attend() -> t.Any:
        return buy(ana, tier) if tier else rsvp(ana, event)

    body = assert_refused(attend(), "requires_full_profile", "complete_profile")
    assert body["missing_profile_fields"] == ["profile_picture", "pronouns", "name"]
    assert_no_place(ana, event)

    profile = {"preferred_name": "Ana", "pronouns": "they/them", "first_name": "Ana", "last_name": "Example"}
    assert_accepted(act(ana, "PUT", "update-profile", profile))
    body = assert_refused(attend(), "requires_full_profile", "complete_profile")
    assert body["missing_profile_fields"] == ["profile_picture"]

    picture = SimpleUploadedFile("me.png", _PIXEL, content_type="image/png")
    assert_accepted(client_for(ana).post(reverse("api:upload-profile-picture"), {"profile_picture": picture}))
    assert status_of(ana, event)["allowed"] is True
    assert_accepted(attend())
    if step == "checkout":
        assert_active_tickets(ana, event)
    else:
        assert places(ana, event) == (0, 1)
