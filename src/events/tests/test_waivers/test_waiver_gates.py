"""Unit tests for the invitation waivers, through the eligibility service and the event manager.

Each waiver lifts exactly one rule. The tests run over the five waivers that have a reader. The blocked
scenarios come from ``conftest.waiver_scenario``. ``waives_purchase`` has no reader (#1961): one test pins it.
"""

import datetime as dt

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, Organization
from events.service.event_manager import EligibilityService, EventManager, Reasons
from events.service.event_manager.types import EventUserEligibility, UserIsIneligibleError

from .conftest import (
    ALL_WAIVER_FIELDS,
    READABLE_WAIVERS,
    WaiverScenario,
    WaiverScenarioFactory,
    invite,
    invite_pending,
    make_event,
)

pytestmark = pytest.mark.django_db

waiver_param = pytest.mark.parametrize("waiver", READABLE_WAIVERS)


def _check(user: RevelUser, event: Event) -> EventUserEligibility:
    """Run a fresh eligibility check (the service prefetches the invitation, so never reuse one)."""
    return EligibilityService(user, event).check_eligibility()


def _assert_blocked(scenario: WaiverScenario, user: RevelUser | None = None) -> None:
    """Assert that the scenario rule blocks ``user`` (default: the scenario user)."""
    result = _check(user or scenario.user, scenario.event)
    assert result.allowed is False
    assert result.reason_code == scenario.reason_code


def _assert_honoured(scenario: WaiverScenario) -> None:
    """Assert that the scenario rule no longer blocks the scenario user."""
    result = _check(scenario.user, scenario.event)
    if scenario.honoured_reason_code is None:
        assert result.allowed is True, result.reason
    else:
        assert result.allowed is False
        assert result.reason_code == scenario.honoured_reason_code
    assert result.reason_code != scenario.reason_code


@waiver_param
def test_waiver_blocked_without_invitation(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """With no invitation, the scenario rule blocks the user."""
    _assert_blocked(waiver_scenario(waiver))


@waiver_param
def test_waiver_honoured_when_true(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """An invitation with the waiver lifts the rule."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, scenario.user, **{waiver: True})
    _assert_honoured(scenario)


@waiver_param
def test_waiver_not_honoured_when_false(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """An invitation with the waiver set to False does not lift the rule."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, scenario.user, **{waiver: False})
    _assert_blocked(scenario)


@waiver_param
def test_waiver_on_other_event_invitation_not_honoured(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, waiver: str
) -> None:
    """An invitation with the waiver for another event does not lift the rule."""
    scenario = waiver_scenario(waiver)
    other_event = make_event(organization, "Other event", scenario.kind)
    invite(other_event, scenario.user, **{waiver: True})
    _assert_blocked(scenario)


@waiver_param
def test_waiver_on_other_users_invitation_not_honoured(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory, waiver: str
) -> None:
    """An invitation with the waiver for another user does not lift the rule."""
    scenario = waiver_scenario(waiver)
    invite(scenario.event, revel_user_factory(), **{waiver: True})
    _assert_blocked(scenario)


@waiver_param
def test_other_waivers_do_not_unlock_this_rule(waiver_scenario: WaiverScenarioFactory, waiver: str) -> None:
    """Every other waiver set to True does not lift this rule.

    ``waives_questionnaire`` is left out for the apply deadline: it removes the need to apply, which
    lifts that block too (see ``test_questionnaire_waiver_also_lifts_apply_deadline_block``).
    """
    scenario = waiver_scenario(waiver)
    others = {
        name: True
        for name in ALL_WAIVER_FIELDS
        if name != waiver and not (waiver == "waives_apply_deadline" and name == "waives_questionnaire")
    }
    invite(scenario.event, scenario.user, **others, **{waiver: False})
    _assert_blocked(scenario)


@waiver_param
def test_pending_invitation_has_no_effect_before_registration(
    waiver_scenario: WaiverScenarioFactory, waiver: str
) -> None:
    """A pending invitation (by email) with the waiver does not lift the rule for a user who has the same email."""
    scenario = waiver_scenario(waiver)
    invite_pending(scenario.event, scenario.user.email, **{waiver: True})
    _assert_blocked(scenario)


def test_questionnaire_waiver_also_lifts_apply_deadline_block(waiver_scenario: WaiverScenarioFactory) -> None:
    """After the apply deadline, ``waives_questionnaire`` leaves nothing to apply for, so the user is allowed."""
    scenario = waiver_scenario("waives_apply_deadline")
    invite(scenario.event, scenario.user, waives_questionnaire=True)
    assert _check(scenario.user, scenario.event).allowed is True


def test_apply_deadline_waiver_leaves_questionnaire_next_step(waiver_scenario: WaiverScenarioFactory) -> None:
    """With only ``waives_apply_deadline``, the next step is to complete the questionnaire."""
    scenario = waiver_scenario("waives_apply_deadline")
    invite(scenario.event, scenario.user, waives_apply_deadline=True)
    result = _check(scenario.user, scenario.event)
    assert result.reason_code == Reasons.QUESTIONNAIRE_MISSING.code
    assert result.next_step == "complete_questionnaire"


# --- capacity: EventManager._assert_capacity -------------------------------------------------------------------


def test_assert_capacity_honours_override(waiver_scenario: WaiverScenarioFactory) -> None:
    """``overrides_max_attendees`` lets the user pass the locked capacity check on a full RSVP event."""
    scenario = waiver_scenario("overrides_max_attendees")
    invite(scenario.event, scenario.user, overrides_max_attendees=True)
    EventManager(scenario.user, scenario.event)._assert_capacity(use_tickets=False, tier=None)


def test_assert_capacity_blocks_without_override(waiver_scenario: WaiverScenarioFactory) -> None:
    """Without the override, the locked capacity check refuses the user on a full RSVP event."""
    scenario = waiver_scenario("overrides_max_attendees")
    invite(scenario.event, scenario.user, overrides_max_attendees=False)
    with pytest.raises(UserIsIneligibleError) as exc_info:
        EventManager(scenario.user, scenario.event)._assert_capacity(use_tickets=False, tier=None)
    assert exc_info.value.eligibility.reason_code == Reasons.EVENT_IS_FULL.code


def test_assert_capacity_ignores_other_users_override(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory
) -> None:
    """The override of another user's invitation does not help the user."""
    scenario = waiver_scenario("overrides_max_attendees")
    invite(scenario.event, revel_user_factory(), overrides_max_attendees=True)
    with pytest.raises(UserIsIneligibleError):
        EventManager(scenario.user, scenario.event)._assert_capacity(use_tickets=False, tier=None)


def test_rsvp_yes_honours_override_on_full_event(waiver_scenario: WaiverScenarioFactory) -> None:
    """``EventManager.rsvp`` registers the invitee on a full event, and refuses a user without the override."""
    scenario = waiver_scenario("overrides_max_attendees")
    invite(scenario.event, scenario.user, overrides_max_attendees=True)
    rsvp = EventManager(scenario.user, scenario.event).rsvp(EventRSVP.RsvpStatus.YES)
    assert rsvp.status == EventRSVP.RsvpStatus.YES


def test_rsvp_yes_refused_on_full_event_without_override(
    waiver_scenario: WaiverScenarioFactory, revel_user_factory: RevelUserFactory
) -> None:
    """``EventManager.rsvp`` refuses a user without the override on a full event."""
    scenario = waiver_scenario("overrides_max_attendees")
    with pytest.raises(UserIsIneligibleError) as exc_info:
        EventManager(scenario.user, scenario.event).rsvp(EventRSVP.RsvpStatus.YES)
    assert exc_info.value.eligibility.reason_code == scenario.reason_code
    assert not EventRSVP.objects.filter(event=scenario.event, user=scenario.user).exists()


def test_ticket_event_capacity_override_honoured_by_eligibility(waiver_scenario: WaiverScenarioFactory) -> None:
    """On a full ticketed event, the override lifts the event-level availability rule (the ticket count)."""
    scenario = waiver_scenario("overrides_max_attendees", kind="ticket")
    _assert_blocked(scenario)
    invite(scenario.event, scenario.user, overrides_max_attendees=True)
    assert _check(scenario.user, scenario.event).reason_code != scenario.reason_code


# --- waivers that do nothing on some events --------------------------------------------------------------------


def test_rsvp_deadline_waiver_irrelevant_on_ticket_event(
    organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """A ticketed event has no RSVP deadline gate, so the past ``rsvp_before`` never blocks, with or without waiver."""
    event = make_event(organization, "Ticket event", "ticket", rsvp_before=timezone.now() - dt.timedelta(hours=1))
    user = revel_user_factory()
    assert _check(user, event).reason_code != Reasons.RSVP_DEADLINE_PASSED.code
    invite(event, user, waives_rsvp_deadline=True)
    assert _check(user, event).reason_code != Reasons.RSVP_DEADLINE_PASSED.code


def test_waives_purchase_has_no_effect_on_eligibility(
    waiver_scenario: WaiverScenarioFactory, organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """``waives_purchase`` is not read by any eligibility gate (#1961): it lifts none of the blocked scenarios."""
    for waiver in READABLE_WAIVERS:
        scenario = waiver_scenario(waiver)
        invite(scenario.event, scenario.user, waives_purchase=True)
        _assert_blocked(scenario)


def test_waives_purchase_does_not_change_an_allowed_result(
    organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """On an open RSVP event, an invitation with only ``waives_purchase`` gives the same result as none."""
    event = make_event(organization, "Plain event")
    user, invited = revel_user_factory(), revel_user_factory()
    invite(event, invited, waives_purchase=True)
    assert _check(invited, event).allowed is _check(user, event).allowed is True
