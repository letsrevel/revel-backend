"""The ways in: every path that gives a person a Ticket or an EventRSVP, and the rules it skips.

One shared check per moment:

- reserve (a person takes a place): ``EventManager.check_eligibility`` and the assertions of
  ``BatchTicketService.create_batch``; for a series pass, ``assert_events_eligible``.
- pay (the payment step of a reservation): ``pending_checkout.assert_reservation_payable``. It creates no row.
- staff-issued (staff give a place): :func:`assert_staff_can_issue`. A ban does not refuse; the answer
  reports it as ``holder_banned``.
- pass extension (a held pass gets a ticket for one more event): ``series_pass_event_checks.refuses_new_tickets``.

``tests/test_ways_in_guard.py`` fails when code creates a row outside :data:`WAYS_IN`.
"""

import enum
from dataclasses import dataclass, field

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from events.models import Event


def assert_staff_can_issue(event: Event) -> None:
    """Refuse a ticket or RSVP that staff give out for a cancelled or finished event.

    A DRAFT or CLOSED event is allowed: staff prepare the guest list, or add people after sales end.

    Args:
        event: The event. Pass the locked row when the caller writes.

    Raises:
        HttpError: 400 when the event is CANCELLED or its end is in the past.
    """
    if event.status == Event.EventStatus.CANCELLED:
        raise HttpError(400, str(_("This event is cancelled.")))
    if event.end < timezone.now():
        raise HttpError(400, str(_("This event has finished.")))


class Rule(enum.StrEnum):
    """The participation rules. A way in enforces a rule that applies to it, or declares it as skipped."""

    EVENT_STATE = "the event is open and not finished"
    BAN = "the person is not banned or blacklisted"
    NAME_MATCH = "the name does not look like a blacklist entry"
    INVITATION = "a private event needs an invitation"
    MEMBERSHIP = "a members-only event needs a membership"
    QUESTIONNAIRE = "the admission questionnaire is passed"
    PROFILE = "the profile is complete"
    DEADLINE = "the RSVP or application deadline is not over"
    EVENT_KIND = "tickets for ticketed events, RSVPs for the others"
    TIER_ACCESS = "the person may see and buy the tier"
    SALE_WINDOW = "the tier is on sale"
    PERSON_LIMIT = "the tickets per person stay under the limit"
    CAPACITY = "there is a free place"


@dataclass(frozen=True)
class WayIn:
    """One path that creates rows.

    Attributes:
        sites: ``path::function`` of each function that creates the row or calls a shared writer.
        check: Name of the shared check that the function, or the writer it calls, must call.
            Empty only for the Django admin.
        skips: The rules this way in does not apply, or applies only in part, each with the reason.
    """

    sites: tuple[str, ...]
    check: str
    skips: dict[Rule, str] = field(default_factory=dict)


_PERSON_RULES = (Rule.BAN, Rule.NAME_MATCH, Rule.INVITATION, Rule.MEMBERSHIP, Rule.QUESTIONNAIRE, Rule.PROFILE)
_ORGANIZERS = "The owner and staff are exempt: they run the event (PrivilegedAccessGate)."
_WAIVED = "An invitation can waive it."
_YES_CAN_CHANGE = "A person who said yes can always change the answer."
_GUEST_YES = "A guest who said yes can always change to no or maybe. The email goes out, the confirmation saves it."
_STAFF_DECIDE = "Staff decide who gets in."
_STAFF_SEE_BAN = "Staff decide: the action goes through and the answer has holder_banned."
_STAFF_STATE = "A draft or closed event is allowed; a cancelled or finished one is refused."
_PASS_COVERS = "The pass has its own rule, checked when it is bought."
_PAID_FOR_SEASON = "The holder already has the pass, so the new event asks for nothing more."
_ADMIN = "Platform staff with the Django add permission only: a repair tool, not a product flow."

_WAIVABLE_RULES = (Rule.MEMBERSHIP, Rule.QUESTIONNAIRE, Rule.DEADLINE)


def _reserve_skips(reason: str) -> dict[Rule, str]:
    """The person, state and deadline rules with ``reason``; the rules an invitation can waive say so too."""
    skips = dict.fromkeys((*_PERSON_RULES, Rule.EVENT_STATE, Rule.DEADLINE), reason)
    return skips | dict.fromkeys(_WAIVABLE_RULES, f"{reason} {_WAIVED}")


WAYS_IN: dict[str, WayIn] = {
    "signed-in checkout": WayIn(
        sites=("events/controllers/event_public/tickets.py::multi_tier_checkout",),
        check="check_eligibility",
        skips={
            **_reserve_skips(_ORGANIZERS),
            Rule.EVENT_STATE: f"{_ORGANIZERS} create_batch refuses a cancelled event for everyone.",
            Rule.TIER_ACCESS: "The owner and staff are exempt from who may buy; the tier must still be visible.",
        },
    ),
    "guest checkout": WayIn(
        sites=(
            "events/service/guest.py::_check_out_as_guest",
            "events/service/guest_ticket_confirmation.py::_issue_tickets",
        ),
        check="check_eligibility",
        skips={
            **dict.fromkeys(_WAIVABLE_RULES, _WAIVED),
            Rule.PERSON_LIMIT: "The request checks the cart on its own; the confirmation also counts the held tickets "
            "and the earlier uses of a discount code. "
            "An online cart that reserves at the request counts them there.",
        },
    ),
    "signed-in RSVP": WayIn(
        sites=(
            "events/controllers/event_public/attendance.py::rsvp_event",
            "telegram/routers/events.py::cb_handle_rsvp",
        ),
        check="check_eligibility",
        skips={
            **_reserve_skips(f"{_ORGANIZERS} {_YES_CAN_CHANGE}"),
            Rule.EVENT_STATE: "The owner and staff can say yes to a draft or closed event. "
            f"A new yes to a cancelled or finished event is refused for everyone. {_YES_CAN_CHANGE}",
            Rule.CAPACITY: _WAIVED,
        },
    ),
    "guest RSVP": WayIn(
        sites=("events/service/guest.py::confirm_guest_action",),
        check="check_eligibility",
        skips={**_reserve_skips(_GUEST_YES), Rule.CAPACITY: _WAIVED},
    ),
    "series pass purchase": WayIn(
        sites=("events/service/series_pass_purchase.py::purchase",),
        check="_assert_covered_events_eligible",
        skips={
            **dict.fromkeys((Rule.NAME_MATCH, Rule.PROFILE, Rule.QUESTIONNAIRE, Rule.EVENT_STATE), _ORGANIZERS),
            **dict.fromkeys((Rule.INVITATION, Rule.MEMBERSHIP), "A pass covers only public events."),
            **dict.fromkeys((Rule.TIER_ACCESS, Rule.SALE_WINDOW), "The pass has its own buyers and sale window."),
            Rule.PERSON_LIMIT: "A pass gives one ticket per event; tickets bought on their own do not count.",
        },
    ),
    "series pass extension": WayIn(
        sites=(
            "events/tasks/series_pass.py::_extend_holder",
            "events/service/series_pass_holder_service.py::backfill_missing_tickets",
        ),
        check="refuses_new_tickets",
        skips={
            **dict.fromkeys((Rule.BAN, Rule.NAME_MATCH), _ORGANIZERS),
            Rule.EVENT_STATE: "A closed event is allowed; a draft, cancelled or started one gives no ticket.",
            **dict.fromkeys((Rule.INVITATION, Rule.MEMBERSHIP), "A pass covers only public events."),
            **dict.fromkeys((Rule.TIER_ACCESS, Rule.SALE_WINDOW), _PASS_COVERS),
            **dict.fromkeys((Rule.QUESTIONNAIRE, Rule.PROFILE, Rule.DEADLINE, Rule.PERSON_LIMIT), _PAID_FOR_SEASON),
        },
    ),
    "box office": WayIn(
        sites=("events/service/seating/box_office.py::sell",),
        check="assert_staff_can_issue",
        skips={
            Rule.EVENT_STATE: _STAFF_STATE,
            Rule.BAN: _STAFF_SEE_BAN,
            **dict.fromkeys(
                (
                    Rule.NAME_MATCH,
                    Rule.INVITATION,
                    Rule.MEMBERSHIP,
                    Rule.QUESTIONNAIRE,
                    Rule.PROFILE,
                    Rule.DEADLINE,
                    Rule.TIER_ACCESS,
                    Rule.SALE_WINDOW,
                    Rule.PERSON_LIMIT,
                ),
                _STAFF_DECIDE,
            ),
        },
    ),
    "staff RSVP": WayIn(
        sites=("events/service/rsvp_admin_service.py::upsert_rsvp",),
        check="assert_staff_can_issue",
        skips={
            Rule.EVENT_STATE: _STAFF_STATE,
            Rule.BAN: _STAFF_SEE_BAN,
            **dict.fromkeys(
                (
                    Rule.NAME_MATCH,
                    Rule.INVITATION,
                    Rule.MEMBERSHIP,
                    Rule.QUESTIONNAIRE,
                    Rule.PROFILE,
                    Rule.DEADLINE,
                    Rule.EVENT_KIND,
                    Rule.CAPACITY,
                ),
                _STAFF_DECIDE,
            ),
        },
    ),
    "Django admin RSVP": WayIn(
        sites=("events/admin/event.py::EventRSVPAdmin", "events/admin/base.py::EventRSVPInline"),
        check="",
        skips=dict.fromkeys(Rule, _ADMIN),
    ),
}
