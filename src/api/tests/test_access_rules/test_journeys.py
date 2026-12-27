"""Whole evenings: several people meet the same rules one after the other, and every step is a request."""

import pytest

from api.tests.helpers.access import (
    assert_accepted,
    assert_active_tickets,
    assert_no_place,
    assert_refused,
    buy,
    review,
    status_of,
    submit,
)
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.viewers import person

pytestmark = pytest.mark.django_db


def test_j1_screened_party(organizer: Organizer) -> None:
    """Two events share a questionnaire with two attempts; a second questionnaire is asked for each event."""
    first, second = (organizer.event(requires_ticket=True) for _ in range(2))
    first_tier, second_tier = organizer.tier(first), organizer.tier(second)
    screening = organizer.questionnaire(first, second, max_attempts=2)
    ana, ben = person("ana"), person("ben")

    # Ana answers, waits, is approved and gets her ticket.
    assert status_of(ana, first)["next_step"] == "complete_questionnaire"
    assert_refused(buy(ana, first_tier), "questionnaire_missing", "complete_questionnaire")
    assert_accepted(submit(ana, first, screening))
    assert status_of(ana, first)["next_step"] == "wait_for_questionnaire_evaluation"
    assert_refused(buy(ana, first_tier), "questionnaire_pending_review", "wait_for_questionnaire_evaluation")
    assert_no_place(ana, first)
    review(screening, ana, "approved")
    assert_accepted(buy(ana, first_tier))
    assert_active_tickets(ana, first)

    # Ben is rejected once at each event: that is one set of two attempts.
    assert_accepted(submit(ben, first, screening))
    review(screening, ben, "rejected")
    assert_accepted(submit(ben, second, screening))
    review(screening, ben, "rejected")
    for event, tier in ((first, first_tier), (second, second_tier)):
        assert submit(ben, event, screening).status_code == 400
        assert_refused(buy(ben, tier), "questionnaire_failed")
        assert_no_place(ben, event)

    # A questionnaire that is asked for each event counts the attempts for each event.
    third, fourth = (organizer.event(requires_ticket=True) for _ in range(2))
    organizer.tier(third)
    fourth_tier = organizer.tier(fourth)
    each = organizer.questionnaire(third, fourth, name="Each time", per_event=True)
    assert_accepted(submit(ben, third, each))
    review(each, ben, "rejected")
    assert submit(ben, third, each).status_code == 400
    assert_accepted(submit(ben, fourth, each))
    review(each, ben, "approved")
    assert_accepted(buy(ben, fourth_tier))
    assert_active_tickets(ben, fourth)
    assert_no_place(ben, third)
