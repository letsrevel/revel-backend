"""A covered event must keep requiring a ticket while a series pass covers it (#1600).

The coverage gate accepts only ticketed events. An RSVP-only event has no ticket for the pass to issue, so the change
is refused, as the event type and series changes of #1598. The API sets ``requires_ticket`` only at create time
(``EventCreateSchema``) and the Django admin only on add (#1295), so this rule guards the other model saves.

A status change stays allowed (owner decision D1): a pass purchase already refuses a covered event that is not
OPEN, and a cancel is the pro-rata path.
"""

import pytest
from django.core.exceptions import ValidationError
from django.forms import modelform_factory

from events.models import Event, SeriesPass
from events.tests.test_series_pass.covered_events import cover

pytestmark = pytest.mark.django_db


def test_a_model_save_refuses_rsvp_only_on_a_covered_event(series_pass: SeriesPass) -> None:
    event, _ = cover(series_pass, "covered", days=3)
    event.requires_ticket = False

    with pytest.raises(ValidationError) as exc:
        event.save()

    assert set(exc.value.message_dict) == {"requires_ticket"}


def test_a_model_form_gets_the_error_on_requires_ticket(series_pass: SeriesPass) -> None:
    """The Django admin shows ``requires_ticket`` read-only on change (#1295); another model form gets the error."""
    event, _ = cover(series_pass, "covered", days=3)
    form_class = modelform_factory(Event, fields=["requires_ticket"])

    form = form_class(data={}, instance=event)  # an unticked checkbox sends nothing

    assert not form.is_valid()
    assert "requires_ticket" in form.errors


def test_an_event_that_no_pass_covers_can_become_rsvp_only(series_pass: SeriesPass) -> None:
    event, _ = cover(series_pass, "covered", days=3)
    event.series_pass_links.all().delete()
    event.requires_ticket = False

    event.save()

    assert Event.objects.get(pk=event.pk).requires_ticket is False


def test_an_older_rsvp_only_covered_event_stays_editable(series_pass: SeriesPass) -> None:
    """An event that broke the rule before the check can still be saved for other edits."""
    event, _ = cover(series_pass, "covered", days=3)
    Event.objects.filter(pk=event.pk).update(requires_ticket=False)
    event.refresh_from_db()
    event.name = "Renamed"

    event.save()

    assert Event.objects.get(pk=event.pk).name == "Renamed"


def test_a_covered_event_can_require_a_ticket_again(series_pass: SeriesPass) -> None:
    event, _ = cover(series_pass, "covered", days=3)
    Event.objects.filter(pk=event.pk).update(requires_ticket=False)
    event.refresh_from_db()
    event.requires_ticket = True

    event.save()

    assert Event.objects.get(pk=event.pk).requires_ticket is True


@pytest.mark.parametrize("status", [Event.EventStatus.CLOSED, Event.EventStatus.DRAFT, Event.EventStatus.CANCELLED])
def test_a_status_change_of_a_covered_event_is_not_refused(series_pass: SeriesPass, status: str) -> None:
    """Owner decision D1: the purchase refuses a covered event that is not OPEN, so the change itself is allowed."""
    event, _ = cover(series_pass, "covered", days=3)
    event.status = status

    event.save()

    assert Event.objects.get(pk=event.pk).status == status
