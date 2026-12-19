"""Shared "blocked scenario" builders for the invitation waiver tests.

An invitation carries waivers. Each waiver switches off exactly one rule. To test a waiver you need an
event and a user where *only that rule* blocks. ``waiver_scenario`` builds this pair.

Use it like this::

    scenario = waiver_scenario("waives_membership_required")
    assert EligibilityService(scenario.user, scenario.event).check_eligibility().reason_code == scenario.reason_code
    invite(scenario.event, scenario.user, waives_membership_required=True)
    # now the user passes the rule

Reason codes, per waiver, without and with the waiver:

==============================  ===============================  ==================================
waiver                          blocked (no waiver)              honoured (waiver on)
==============================  ===============================  ==================================
waives_questionnaire            QUESTIONNAIRE_MISSING            allowed
waives_membership_required      MEMBERS_ONLY                     allowed
waives_rsvp_deadline            RSVP_DEADLINE_PASSED             allowed
waives_apply_deadline           APPLICATION_DEADLINE_PASSED      QUESTIONNAIRE_MISSING (see below)
overrides_max_attendees         EVENT_IS_FULL                    allowed
==============================  ===============================  ==================================

``waives_apply_deadline`` only removes the *deadline*. The user still has to apply. The scenario user has
not submitted the required questionnaire, so with the waiver the questionnaire gate blocks next
(``QUESTIONNAIRE_MISSING``, next step ``COMPLETE_QUESTIONNAIRE``). That is the honoured outcome
(``WaiverScenario.honoured_reason_code``). ``waives_purchase`` is read by checkout, not by a gate (#1961),
so it has no scenario.

Every event is OPEN, public, in the future, with its default tier on sale. The user has a verified email.
``requires_full_profile`` stays off, so the profile gate does not interfere.
"""

import dataclasses
import datetime as dt
import typing as t

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Event,
    EventInvitation,
    EventRSVP,
    Organization,
    OrganizationQuestionnaire,
    PendingEventInvitation,
    Ticket,
    TicketTier,
)
from events.service.event_manager.enums import ReasonCode
from questionnaires.models import Questionnaire

#: The five waivers that an eligibility gate reads (waives_purchase is read by checkout, #1961).
READABLE_WAIVERS: tuple[str, ...] = (
    "waives_questionnaire",
    "waives_membership_required",
    "waives_rsvp_deadline",
    "waives_apply_deadline",
    "overrides_max_attendees",
)

#: Every waiver field on ``EventInvitation`` and ``PendingEventInvitation``.
ALL_WAIVER_FIELDS: tuple[str, ...] = (*READABLE_WAIVERS, "waives_purchase")

ScenarioKind = t.Literal["rsvp", "ticket"]
WaiverScenarioFactory = t.Callable[..., "WaiverScenario"]


@dataclasses.dataclass(frozen=True)
class WaiverScenario:
    """An event and a user where exactly one rule blocks, and the waiver that lifts it.

    Attributes:
        event: An OPEN event.
        user: A user with no invitation. The ``reason_code`` rule blocks this user.
        waiver: The invitation field that lifts the rule, for example ``waives_questionnaire``.
        reason_code: The reason code of the block, when the user has no waiver.
        kind: ``"rsvp"`` for a ``requires_ticket=False`` event, ``"ticket"`` for a ticketed event.
        honoured_reason_code: The reason code when the waiver is on. ``None`` means the user is allowed.
            Only ``waives_apply_deadline`` sets it (``QUESTIONNAIRE_MISSING``).
    """

    event: Event
    user: RevelUser
    waiver: str
    reason_code: ReasonCode
    kind: ScenarioKind
    honoured_reason_code: ReasonCode | None = None


def invite(event: Event, user: RevelUser, **waivers: bool) -> EventInvitation:
    """Create an ``EventInvitation`` for ``user`` with the given waivers (for example ``waives_questionnaire=True``)."""
    return EventInvitation.objects.create(event=event, user=user, **waivers)


def invite_pending(event: Event, email: str, **waivers: bool) -> PendingEventInvitation:
    """Create a ``PendingEventInvitation`` for an email with the given waivers."""
    return PendingEventInvitation.objects.create(event=event, email=email, **waivers)


def make_event(organization: Organization, name: str, kind: ScenarioKind = "rsvp", **fields: t.Any) -> Event:
    """Create an OPEN public future event with its default tier on sale. ``fields`` override the defaults."""
    start = timezone.now() + dt.timedelta(days=7)
    defaults: dict[str, t.Any] = {
        "organization": organization,
        "name": name,
        "slug": name.lower().replace(" ", "-"),
        "visibility": Event.Visibility.PUBLIC,
        "event_type": Event.EventType.PUBLIC,
        "status": Event.EventStatus.OPEN,
        "start": start,
        "end": start + dt.timedelta(hours=3),
        "requires_ticket": kind == "ticket",
        "max_attendees": 0,
    }
    event = Event.objects.create(**{**defaults, **fields})
    event.ticket_tiers.update(sales_paused=False)  # the default tier starts paused (#1766)
    return event


def require_questionnaire(event: Event) -> OrganizationQuestionnaire:
    """Link a published ADMISSION questionnaire to the event, so a user needs a submission to attend."""
    questionnaire = Questionnaire.objects.create(
        name="Admission", status=Questionnaire.QuestionnaireStatus.PUBLISHED, min_score=0
    )
    org_questionnaire = OrganizationQuestionnaire.objects.create(
        organization=event.organization,
        questionnaire=questionnaire,
        questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
    )
    org_questionnaire.events.add(event)
    return org_questionnaire


def fill_event(event: Event, taker: RevelUser) -> None:
    """Make ``taker`` use the only seat of ``event``, with a YES RSVP or an active ticket by event kind."""
    if event.requires_ticket:
        tier = TicketTier.objects.filter(event=event).first() or TicketTier.objects.create(event=event, name="General")
        Ticket.objects.create(event=event, user=taker, tier=tier, guest_name="Taker", status=Ticket.TicketStatus.ACTIVE)
    else:
        EventRSVP.objects.create(event=event, user=taker, status=EventRSVP.RsvpStatus.YES)


@pytest.fixture
def waiver_scenario(organization: Organization, revel_user_factory: RevelUserFactory) -> WaiverScenarioFactory:
    """Factory ``waiver_scenario(waiver, kind="rsvp") -> WaiverScenario`` (see the module docstring).

    ``kind="ticket"`` builds a ticketed event instead of an RSVP event. ``waives_rsvp_deadline`` has no
    ticket variant, because the RSVP deadline gate skips ticketed events (``ValueError``).
    Each call builds a new event and a new user, so one test can build several scenarios.
    """
    counter = 0

    def build(waiver: str, kind: ScenarioKind = "rsvp") -> WaiverScenario:
        nonlocal counter
        counter += 1
        name = f"Waiver {waiver} {kind} {counter}"
        user = revel_user_factory()
        past = timezone.now() - dt.timedelta(hours=1)
        honoured: ReasonCode | None = None

        if waiver == "waives_questionnaire":
            event = make_event(organization, name, kind)
            require_questionnaire(event)
            reason = ReasonCode.QUESTIONNAIRE_MISSING
        elif waiver == "waives_membership_required":
            event = make_event(
                organization,
                name,
                kind,
                event_type=Event.EventType.MEMBERS_ONLY,
                visibility=Event.Visibility.MEMBERS_ONLY,
            )
            reason = ReasonCode.MEMBERS_ONLY
        elif waiver == "waives_rsvp_deadline":
            if kind == "ticket":
                raise ValueError("The RSVP deadline gate skips ticketed events: there is no ticket scenario.")
            event = make_event(organization, name, kind, rsvp_before=past)
            reason = ReasonCode.RSVP_DEADLINE_PASSED
        elif waiver == "waives_apply_deadline":
            event = make_event(organization, name, kind, apply_before=past)
            require_questionnaire(event)
            reason = ReasonCode.APPLICATION_DEADLINE_PASSED
            honoured = ReasonCode.QUESTIONNAIRE_MISSING
        elif waiver == "overrides_max_attendees":
            event = make_event(organization, name, kind, max_attendees=1)
            fill_event(event, revel_user_factory())
            reason = ReasonCode.EVENT_IS_FULL
        else:
            raise ValueError(f"No scenario for waiver {waiver!r}.")
        return WaiverScenario(
            event=event, user=user, waiver=waiver, reason_code=reason, kind=kind, honoured_reason_code=honoured
        )

    return build
