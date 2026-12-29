"""End-to-end waitlist lifecycle tests.

A pending offer reserves its seat: the event manager refuses the RSVP of a person without an offer.
"""

import datetime as dt
import uuid

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, WaitlistOffer
from events.service.event_manager.manager import EventManager
from events.service.event_manager.types import UserIsIneligibleError

pytestmark = pytest.mark.django_db


def _configure_rsvp_event(event: Event, *, capacity: int, batch_size: int = 3) -> None:
    """Enable advanced waitlist on the event with FIFO selection."""
    event.requires_ticket = False
    event.max_attendees = capacity
    event.waitlist_open = True
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.waitlist_batch_size = batch_size
    event.save()


def _fill_with_yes_rsvps(event: Event, factory: RevelUserFactory, n: int) -> list[RevelUser]:
    """Create N YES RSVPs and set the denormalized attendee_count field."""
    users = [factory() for _ in range(n)]
    for u in users:
        EventRSVP.objects.create(event=event, user=u, status=EventRSVP.RsvpStatus.YES)
    Event.objects.filter(pk=event.pk).update(attendee_count=n)
    event.refresh_from_db()
    return users


class TestNonOfferHolderBlocked:
    """A non-offer-holder trying to RSVP YES while seats are reserved must be blocked."""

    def test_intruder_gets_reserved_reason(self, event: Event, revel_user_factory: RevelUserFactory) -> None:
        from events.service.event_manager.enums import NextStep

        _configure_rsvp_event(event, capacity=5, batch_size=1)
        _fill_with_yes_rsvps(event, revel_user_factory, n=4)
        holder = revel_user_factory()
        WaitlistOffer.objects.create(
            event=event,
            user=holder,
            expires_at=timezone.now() + dt.timedelta(hours=1),
            batch_id=uuid.uuid4(),
        )

        intruder = revel_user_factory()
        with pytest.raises(UserIsIneligibleError) as exc:
            EventManager(intruder, event).rsvp(EventRSVP.RsvpStatus.YES)

        eligibility = exc.value.eligibility
        assert eligibility.allowed is False
        assert eligibility.next_step in {NextStep.JOIN_WAITLIST, NextStep.WAIT_FOR_OPEN_SPOT}
        assert eligibility.reason is not None
        assert "reserved" in eligibility.reason.lower() or "full" in eligibility.reason.lower()
