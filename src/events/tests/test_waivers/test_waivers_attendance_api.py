"""API tests for the invitation waivers on the attendance endpoints.

The tests call the real endpoints as the scenario user: ``get_my_event_status``, ``rsvp_event``,
``join_waitlist`` and ``submit_questionnaire``. Unit-level cases are in ``test_waiver_gates.py``.
"""

import datetime as dt
import json
import typing as t
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, EventWaitList, Organization, OrganizationQuestionnaire
from events.service.event_manager.enums import ReasonCode
from questionnaires.models import (
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSubmission,
)

from .conftest import (
    READABLE_WAIVERS,
    WaiverScenario,
    WaiverScenarioFactory,
    fill_event,
    invite,
    invite_pending,
    make_event,
    require_questionnaire,
)

pytestmark = pytest.mark.django_db

waiver_param = pytest.mark.parametrize("waiver", READABLE_WAIVERS)

#: A members-only event is hidden from a non-member without an invitation: the endpoints answer 404, not a reason code.
_HIDDEN_WAIVER = "waives_membership_required"

_ENQUEUE = "events.controllers.event_public.attendance.enqueue_waitlist_processing"


def _client(user: RevelUser) -> Client:
    """Return an API client logged in as ``user`` with a JWT."""
    refresh = RefreshToken.for_user(user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


def _my_status(user: RevelUser, event: Event) -> t.Any:
    return _client(user).get(reverse("api:get_my_event_status", kwargs={"event_id": event.pk}))


def _rsvp(user: RevelUser, event: Event, answer: str = "yes") -> t.Any:
    return _client(user).post(
        reverse("api:rsvp_event", kwargs={"event_id": event.pk, "answer": answer}), content_type="application/json"
    )


def _join_waitlist(user: RevelUser, event: Event) -> t.Any:
    return _client(user).post(reverse("api:join_waitlist", kwargs={"event_id": event.pk}))


def _yes_rows(event: Event, user: RevelUser) -> int:
    return EventRSVP.objects.filter(event=event, user=user, status=EventRSVP.RsvpStatus.YES).count()


def _assert_eligibility_honoured(data: dict[str, t.Any], scenario: WaiverScenario) -> None:
    """Assert that an eligibility payload shows the scenario rule as lifted."""
    if scenario.honoured_reason_code is None:
        assert data["allowed"] is True, data
    else:
        assert data["allowed"] is False
        assert data["reason_code"] == scenario.honoured_reason_code
    assert data.get("reason_code") != scenario.reason_code


def _questionnaire_with_mcq(event: Event) -> tuple[Questionnaire, dict[str, t.Any]]:
    """Link a published questionnaire with one mandatory question to ``event``; return it and a ready payload."""
    questionnaire = Questionnaire.objects.create(name="Apply", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    mcq = MultipleChoiceQuestion.objects.create(questionnaire=questionnaire, question="Q", is_mandatory=True)
    option = MultipleChoiceOption.objects.create(question=mcq, option="Yes", is_correct=True)
    org_questionnaire = OrganizationQuestionnaire.objects.create(
        organization=event.organization,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
    )
    org_questionnaire.events.add(event)
    payload = {
        "questionnaire_id": str(questionnaire.pk),
        "status": "ready",
        "multiple_choice_answers": [{"question_id": str(mcq.id), "options_id": [str(option.id)]}],
        "free_text_answers": [],
    }
    return questionnaire, payload


def _submit(user: RevelUser, event: Event, questionnaire: Questionnaire, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:submit_questionnaire", kwargs={"event_id": event.pk, "questionnaire_id": questionnaire.pk})
    return _client(user).post(url, data=json.dumps(payload), content_type="application/json")


# --- GET my-status ---


@waiver_param
def test_my_status_blocked_without_invitation(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """Without an invitation, my-status returns the blocked reason code."""
    scenario = waiver_scenario(waiver)
    response = _my_status(scenario.user, scenario.event)
    if waiver == _HIDDEN_WAIVER:
        assert response.status_code == 404
        return
    assert response.status_code == 200
    assert response.json()["allowed"] is False
    assert response.json()["reason_code"] == scenario.reason_code


@waiver_param
def test_my_status_honoured_with_waiver(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """With the waiver on the invitation, my-status no longer shows the blocked reason code."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, scenario.user, **{waiver: True})
    response = _my_status(scenario.user, scenario.event)
    assert response.status_code == 200
    _assert_eligibility_honoured(response.json(), scenario)


@waiver_param
def test_my_status_waiver_on_other_users_invitation_still_blocked(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory, waiver: str
) -> None:
    """A waiver on another user's invitation does not change my-status for this user."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, revel_user_factory(), **{waiver: True})
    response = _my_status(scenario.user, scenario.event)
    if waiver == _HIDDEN_WAIVER:
        assert response.status_code == 404
        return
    assert response.json()["allowed"] is False
    assert response.json()["reason_code"] == scenario.reason_code


# --- POST rsvp ---


@waiver_param
def test_rsvp_yes_honoured_with_waiver(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """With the waiver, RSVP YES succeeds (or stops at the next gate for the apply-deadline waiver)."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, scenario.user, **{waiver: True})
    response = _rsvp(scenario.user, scenario.event)
    if scenario.honoured_reason_code is None:
        assert response.status_code == 200, response.content
        assert response.json()["status"] == "yes"
        assert _yes_rows(scenario.event, scenario.user) == 1
    else:
        assert response.status_code == 400
        assert response.json()["reason_code"] == scenario.honoured_reason_code
        assert _yes_rows(scenario.event, scenario.user) == 0


@waiver_param
def test_rsvp_yes_refused_without_waiver(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """Without the waiver, RSVP YES returns 400 with the reason code and creates no YES row."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, scenario.user, **{waiver: False})
    response = _rsvp(scenario.user, scenario.event)
    assert response.status_code == 400
    assert response.json()["reason_code"] == scenario.reason_code
    assert _yes_rows(scenario.event, scenario.user) == 0


@waiver_param
def test_rsvp_yes_refused_with_other_users_waiver(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory, waiver: str
) -> None:
    """A waiver on another user's invitation does not let this user RSVP."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, revel_user_factory(), **{waiver: True})
    response = _rsvp(scenario.user, scenario.event)
    if waiver == _HIDDEN_WAIVER:
        assert response.status_code == 404
        assert _yes_rows(scenario.event, scenario.user) == 0
        return
    assert response.status_code == 400
    assert response.json()["reason_code"] == scenario.reason_code
    assert _yes_rows(scenario.event, scenario.user) == 0


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize("override", [True, False])
def test_rsvp_no_and_maybe_are_not_blocked_by_capacity(
    waiver_scenario: WaiverScenarioFactory, answer: str, override: bool
) -> None:
    """RSVP NO and MAYBE succeed on a full event with or without the override."""
    scenario = waiver_scenario("overrides_max_attendees")
    if override:
        invite(scenario.event, scenario.user, overrides_max_attendees=True)
    response = _rsvp(scenario.user, scenario.event, answer)
    assert response.status_code == 200, response.content
    assert response.json()["status"] == answer
    assert _yes_rows(scenario.event, scenario.user) == 0


# --- POST waitlist ---


def _full_event_with_waitlist(organization: Organization, name: str, **fields: t.Any) -> Event:
    """Create a full (1 seat, taken) RSVP event with an open waitlist."""
    event = make_event(organization, name, "rsvp", max_attendees=1, waitlist_open=True, **fields)
    return event


def test_waitlist_override_returns_409(organization: Organization, revel_user_factory: RevelUserFactory) -> None:
    """With the capacity override, the user can register directly, so joining the waitlist gives 409."""
    event = _full_event_with_waitlist(organization, "Waitlist override")
    fill_event(event, revel_user_factory())
    user = revel_user_factory()
    invite(event, user, overrides_max_attendees=True)
    with patch(_ENQUEUE):
        response = _join_waitlist(user, event)
    assert response.status_code == 409
    assert not EventWaitList.objects.filter(event=event, user=user).exists()


def test_waitlist_joins_without_override(organization: Organization, revel_user_factory: RevelUserFactory) -> None:
    """Without the override, a user joins the waitlist of a full event."""
    event = _full_event_with_waitlist(organization, "Waitlist plain")
    fill_event(event, revel_user_factory())
    user = revel_user_factory()
    invite(event, user, overrides_max_attendees=False)
    with patch(_ENQUEUE) as enqueue:
        response = _join_waitlist(user, event)
    assert response.status_code == 200, response.content
    assert EventWaitList.objects.filter(event=event, user=user).count() == 1
    enqueue.assert_called_once()


@pytest.mark.parametrize(
    ("waiver", "blocked_code"),
    [
        ("waives_questionnaire", ReasonCode.QUESTIONNAIRE_MISSING),
        ("waives_membership_required", ReasonCode.MEMBERS_ONLY),
        ("waives_rsvp_deadline", ReasonCode.RSVP_DEADLINE_PASSED),
    ],
)
@pytest.mark.parametrize("waived", [True, False])
def test_waitlist_on_full_event_depends_on_gate_waiver(
    organization: Organization,
    revel_user_factory: RevelUserFactory,
    waiver: str,
    blocked_code: ReasonCode,
    waived: bool,
) -> None:
    """On a full event with one more gate, the waitlist opens only when the waiver lifts that gate."""
    fields: dict[str, t.Any] = {}
    if waiver == "waives_membership_required":
        fields = {"event_type": Event.EventType.MEMBERS_ONLY, "visibility": Event.Visibility.MEMBERS_ONLY}
    elif waiver == "waives_rsvp_deadline":
        fields = {"rsvp_before": timezone.now() - dt.timedelta(hours=1)}
    event = _full_event_with_waitlist(organization, f"Waitlist {waiver}", **fields)
    if waiver == "waives_questionnaire":
        require_questionnaire(event)
    fill_event(event, revel_user_factory())
    user = revel_user_factory()
    invite(event, user, **{waiver: waived})

    with patch(_ENQUEUE):
        response = _join_waitlist(user, event)

    if waived:
        assert response.status_code == 200, response.content
        assert EventWaitList.objects.filter(event=event, user=user).count() == 1
    else:
        assert response.status_code == 400
        assert response.json()["reason_code"] == blocked_code
        assert not EventWaitList.objects.filter(event=event, user=user).exists()


@pytest.mark.parametrize("waived", [True, False])
def test_waitlist_after_apply_deadline_still_needs_the_application(
    organization: Organization, revel_user_factory: RevelUserFactory, waived: bool
) -> None:
    """After the apply deadline, the waiver turns the waitlist refusal from "deadline passed" into "apply first"."""
    event = _full_event_with_waitlist(
        organization, f"Waitlist apply {waived}", apply_before=timezone.now() - dt.timedelta(hours=1)
    )
    require_questionnaire(event)
    fill_event(event, revel_user_factory())
    user = revel_user_factory()
    invite(event, user, waives_apply_deadline=waived)

    with patch(_ENQUEUE):
        response = _join_waitlist(user, event)

    assert response.status_code == 400
    expected = ReasonCode.QUESTIONNAIRE_MISSING if waived else ReasonCode.APPLICATION_DEADLINE_PASSED
    assert response.json()["reason_code"] == expected
    assert not EventWaitList.objects.filter(event=event, user=user).exists()


# --- Questionnaire submit after the apply deadline, pending invitation ---


@pytest.mark.parametrize("waives", [True, False])
def test_submit_after_apply_deadline_via_pending_invitation(
    organization: Organization, revel_user_factory: RevelUserFactory, waives: bool
) -> None:
    """A pending invitation converted at sign-up lets the user submit after the deadline only with the waiver."""
    event = make_event(organization, f"Pending apply {waives}", apply_before=timezone.now() - dt.timedelta(hours=1))
    questionnaire, payload = _questionnaire_with_mcq(event)
    email = f"pending-apply-{waives}@example.com"
    invite_pending(event, email, waives_apply_deadline=waives)
    user = revel_user_factory(email=email)  # the user signal converts the pending invitation

    with patch("events.controllers.event_public.attendance.evaluate_questionnaire_submission.delay"):
        response = _submit(user, event, questionnaire, payload)

    if waives:
        assert response.status_code == 200, response.content
        assert QuestionnaireSubmission.objects.filter(user=user).count() == 1
    else:
        assert response.status_code == 400
        assert "deadline has passed" in response.json()["detail"]
        assert not QuestionnaireSubmission.objects.filter(user=user).exists()


# --- Pending invitation path ---


@waiver_param
def test_rsvp_after_pending_invitation_converted(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory, waiver: str
) -> None:
    """A pending invitation with the waiver converts at sign-up, and the new user's RSVP honours it."""
    scenario = waiver_scenario(waiver)
    email = f"pending-{waiver}@example.com"
    invite_pending(scenario.event, email, **{waiver: True})
    user = revel_user_factory(email=email)

    response = _rsvp(user, scenario.event)

    if scenario.honoured_reason_code is None:
        assert response.status_code == 200, response.content
        assert _yes_rows(scenario.event, user) == 1
    else:
        assert response.status_code == 400
        assert response.json()["reason_code"] == scenario.honoured_reason_code
        assert _yes_rows(scenario.event, user) == 0


@waiver_param
def test_rsvp_refused_after_pending_invitation_without_waiver(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory, waiver: str
) -> None:
    """A pending invitation without the waiver converts at sign-up, and the RSVP is still refused."""
    scenario = waiver_scenario(waiver)
    email = f"pending-plain-{waiver}@example.com"
    invite_pending(scenario.event, email, **{waiver: False})
    user = revel_user_factory(email=email)

    response = _rsvp(user, scenario.event)

    assert response.status_code == 400
    assert response.json()["reason_code"] == scenario.reason_code
    assert _yes_rows(scenario.event, user) == 0
