"""When a waitlist offer ends early, and when no offer is made at all."""

import datetime as dt
import uuid
from unittest import mock

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Blacklist, Event, EventWaitList, Organization, WaitlistOffer
from events.service import event_service, waitlist_service
from events.tests.access_helpers import call, client_for

pytestmark = pytest.mark.django_db

Status = WaitlistOffer.WaitlistOfferStatus


@pytest.fixture
def waitlist_event(event: Event) -> Event:
    """An open RSVP event with one place and an open waitlist."""
    event.status = Event.EventStatus.OPEN
    event.visibility = Event.Visibility.PUBLIC
    event.start = timezone.now() + dt.timedelta(days=1)
    event.end = event.start + dt.timedelta(hours=2)
    event.requires_ticket = False
    event.max_attendees = 1
    event.waitlist_open = True
    event.waitlist_time_window = dt.timedelta(hours=24)
    event.waitlist_batch_size = 1
    event.save()
    return event


def _end(path: str, event: Event, user: RevelUser) -> None:
    """End the offer of ``user`` in the way that ``path`` names."""
    if path == "unusable":
        # A private event without an invitation: the person cannot attend any more.
        Event.objects.filter(pk=event.pk).update(event_type=Event.EventType.PRIVATE)
        waitlist_service.process_waitlist_for_event(event.id)
    elif path == "ban":
        Blacklist.objects.create(organization=event.organization, user=user, created_by=event.organization.owner)
        waitlist_service._clear_shut_out_from_waitlists(event.organization)
    elif path == "leave":
        response = call(client_for(user), "DELETE", "leave_waitlist", event_id=event.pk)
        assert response.status_code == 200, response.content
    elif path == "delete":
        EventWaitList.objects.get(event=event, user=user).delete()
    else:
        event_service.update_status(event, Event.EventStatus.CANCELLED)


@pytest.mark.parametrize("left", [dt.timedelta(hours=5), -dt.timedelta(hours=5)], ids=["running", "past"])
@pytest.mark.parametrize("path", ["unusable", "ban", "leave", "delete", "cancel"])
def test_an_ended_offer_keeps_its_real_end_time(
    waitlist_event: Event,
    organization: Organization,
    revel_user_factory: RevelUserFactory,
    path: str,
    left: dt.timedelta,
) -> None:
    """A running offer ends now. An offer past its time keeps its end."""
    user = revel_user_factory()
    EventWaitList.objects.create(event=waitlist_event, user=user)
    end = timezone.now() + left
    offer = WaitlistOffer.objects.create(event=waitlist_event, user=user, expires_at=end, batch_id=uuid.uuid4())
    before = timezone.now()

    _end(path, waitlist_event, user)

    offer.refresh_from_db()
    assert offer.status == Status.EXPIRED
    if left > dt.timedelta():
        assert before <= offer.expires_at <= timezone.now()
    else:
        assert offer.expires_at == end


def test_an_offer_that_runs_out_while_the_person_leaves_keeps_its_end(
    waitlist_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """The time passes the end of the offer between the query and the save."""
    user = revel_user_factory()
    EventWaitList.objects.create(event=waitlist_event, user=user)
    start = timezone.now()
    end = start + dt.timedelta(seconds=1)
    offer = WaitlistOffer.objects.create(event=waitlist_event, user=user, expires_at=end, batch_id=uuid.uuid4())

    with mock.patch("events.controllers.event_public.attendance.timezone") as clock:
        clock.now.side_effect = [start, start + dt.timedelta(seconds=2)]
        _end("leave", waitlist_event, user)

    offer.refresh_from_db()
    assert (offer.status, offer.expires_at) == (Status.EXPIRED, end)


@pytest.mark.parametrize("state", ["draft", "closed", "cancelled", "finished"])
def test_no_offer_for_an_event_that_nobody_can_attend(
    waitlist_event: Event, revel_user_factory: RevelUserFactory, state: str
) -> None:
    """An event that is not open, or has finished, makes no offer, so nobody loses a turn."""
    EventWaitList.objects.create(event=waitlist_event, user=revel_user_factory())
    now = timezone.now()
    change = (
        {"start": now - dt.timedelta(hours=3), "end": now - dt.timedelta(minutes=1)}
        if state == "finished"
        else {"status": state}
    )
    Event.objects.filter(pk=waitlist_event.pk).update(**change)

    result = waitlist_service.process_waitlist_for_event(waitlist_event.id)

    assert result.status == "disabled"
    assert not WaitlistOffer.objects.filter(event=waitlist_event).exists()


def test_the_lottery_offers_to_everybody_when_the_batch_is_larger(
    waitlist_event: Event, revel_user_factory: RevelUserFactory
) -> None:
    """With the real draw, a fresh person and one with an ended offer both get an offer."""
    Event.objects.filter(pk=waitlist_event.pk).update(
        max_attendees=5, waitlist_batch_size=5, waitlist_lottery_mode=True
    )
    fresh, had_a_turn = revel_user_factory(), revel_user_factory()
    for user in (had_a_turn, fresh):
        EventWaitList.objects.create(event=waitlist_event, user=user)
    WaitlistOffer.objects.create(
        event=waitlist_event,
        user=had_a_turn,
        status=Status.EXPIRED,
        expires_at=timezone.now() - dt.timedelta(hours=1),
        batch_id=uuid.uuid4(),
    )

    result = waitlist_service.process_waitlist_for_event(waitlist_event.id)

    assert result.offers_created == 2
    pending = WaitlistOffer.objects.filter(event=waitlist_event, status=Status.PENDING)
    assert set(pending.values_list("user_id", flat=True)) == {fresh.id, had_a_turn.id}
