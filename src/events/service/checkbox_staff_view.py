"""The checkbox answers that staff read on a single ticket or RSVP (#2071).

The callers must not call these for an OAuth app token: the answers then stay ``null``.
"""

from django.db.models import Exists, OuterRef

from events.models import CheckboxAcceptance, EventRSVP, Ticket
from events.service.checkbox_service import answers_for_ticket


def rsvp_has_answers() -> Exists:
    """The ``has_checkbox_answers`` annotation of an RSVP queryset. It loads no text."""
    return Exists(CheckboxAcceptance.objects.filter(rsvp=OuterRef("pk")))


def attach_ticket_answers(ticket: Ticket) -> None:
    """Set ``checkbox_answers`` and ``checkbox_answered_at``: the event boxes and those of the ticket's tier.

    Args:
        ticket: The ticket. One query when it has answers, else none.
    """
    acceptance = ticket.checkbox_acceptance
    answers = [] if acceptance is None else answers_for_ticket(acceptance.answers, ticket.event_id, ticket.tier_id)
    ticket.checkbox_answers = answers  # type: ignore[attr-defined]
    ticket.checkbox_answered_at = None if acceptance is None else acceptance.answered_at  # type: ignore[attr-defined]


def attach_rsvp_answers(rsvp: EventRSVP) -> None:
    """Set ``checkbox_answers`` and ``checkbox_answered_at`` from the newest answers of the RSVP."""
    newest = CheckboxAcceptance.objects.filter(rsvp=rsvp).order_by("-answered_at", "-created_at").first()
    rsvp.checkbox_answers = [] if newest is None else newest.answers  # type: ignore[attr-defined]
    rsvp.checkbox_answered_at = None if newest is None else newest.answered_at  # type: ignore[attr-defined]
