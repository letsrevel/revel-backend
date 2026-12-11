"""An RSVP to an event deleted after it was loaded answers 404, and writes nothing (#1824)."""

from datetime import datetime

import pytest
from django.http import Http404

from accounts.models import RevelUser
from events.models import Event, EventRSVP, Organization
from events.service.event_manager import EventManager

pytestmark = pytest.mark.django_db


@pytest.fixture
def rsvp_event(organization: Organization, next_week: datetime) -> Event:
    """A public event that takes RSVPs without a ticket."""
    return Event.objects.create(
        organization=organization,
        name="RSVP Delete Event",
        slug="rsvp-delete-event",
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        status=Event.EventStatus.OPEN,
        requires_ticket=False,
        start=next_week,
    )


def test_rsvp_to_a_deleted_event_answers_404(rsvp_event: Event, nonmember_user: RevelUser) -> None:
    """The caller keeps the stale instance; the event lock finds the row gone."""
    manager = EventManager(nonmember_user, rsvp_event)
    Event.objects.filter(pk=rsvp_event.pk).delete()

    with pytest.raises(Http404):
        manager.rsvp(EventRSVP.RsvpStatus.NO)

    assert EventRSVP.objects.count() == 0
