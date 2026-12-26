"""The waitlist of a cancelled event stops: no new offer and no "spot available" notification."""

import typing as t
from datetime import timedelta

import pytest
from django.test import TestCase

from accounts.models import RevelUser
from events.models import Event, EventRSVP, EventWaitList, Organization, WaitlistOffer
from events.tasks import nudge_open_waitlists_task
from events.tests.access_helpers import call, client_for, make_event
from events.tests.payment_step_helpers import ban, cancel_event, make_person
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db

_PENDING = WaitlistOffer.WaitlistOfferStatus.PENDING


def _full_event_with_queue(org: Organization, places: int = 1) -> tuple[Event, EventRSVP, list[RevelUser]]:
    """An RSVP event with no free place: one person goes, two people wait."""
    event = make_event(
        org,
        max_attendees=places,
        waitlist_open=True,
        waitlist_time_window=timedelta(hours=2),
        waitlist_batch_size=1,
    )
    with TestCase.captureOnCommitCallbacks(execute=True):
        rsvp = EventRSVP.objects.create(event=event, user=make_person("ann"), status=EventRSVP.RsvpStatus.YES)
    queue = [make_person("ben"), make_person("cat")]
    for person in queue:
        EventWaitList.objects.create(event=event, user=person)
    return event, rsvp, queue


def _hourly_job() -> None:
    with TestCase.captureOnCommitCallbacks(execute=True):
        nudge_open_waitlists_task()


def _offered(event: Event) -> set[t.Any]:
    return set(WaitlistOffer.objects.filter(event=event, status=_PENDING).values_list("user_id", flat=True))


def _spot_notifications() -> int:
    return Notification.objects.filter(notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE).count()


def _staff_sets_no(rsvp: EventRSVP) -> None:
    client = client_for(rsvp.event.organization.owner)
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = call(
            client, "PUT", "update_rsvp", {"status": "no", "note": ""}, event_id=rsvp.event_id, rsvp_id=rsvp.pk
        )
    assert response.status_code == 200, response.content


def test_hourly_job_offers_nothing_after_a_cancel(organization: Organization) -> None:
    """One of two places is free and offered. The cancel ends that offer, and the next person gets none."""
    event, _, (first, _second) = _full_event_with_queue(organization, places=2)
    _hourly_job()
    assert _offered(event) == {first.pk}

    response, _ = cancel_event(event)
    assert response.status_code == 200, response.content
    _hourly_job()

    assert _offered(event) == set()


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "open"])
def test_a_place_that_staff_free_is_offered_only_while_the_event_is_not_cancelled(
    organization: Organization, cancelled: bool
) -> None:
    event, rsvp, (first, _second) = _full_event_with_queue(organization)
    if cancelled:
        assert cancel_event(event)[0].status_code == 200

    _staff_sets_no(rsvp)

    assert bool(_spot_notifications()) is not cancelled
    assert _offered(event) == (set() if cancelled else {first.pk})


def test_hourly_job_removes_the_entry_of_a_banned_person_after_a_cancel(organization: Organization) -> None:
    """The commit callbacks of the ban do not run here, so the entry is still there when the job starts."""
    event, _, (first, second) = _full_event_with_queue(organization, places=2)
    assert cancel_event(event)[0].status_code == 200
    assert ban(organization, first.email, run_on_commit=False).status_code == 201
    assert EventWaitList.objects.filter(event=event, user=first).exists()

    _hourly_job()

    assert set(EventWaitList.objects.filter(event=event).values_list("user_id", flat=True)) == {second.pk}
    assert _offered(event) == set()


def test_waitlist_runs_again_after_an_un_cancel(organization: Organization) -> None:
    """Nobody holds an offer at the cancel. (An offer that a cancel ended is not offered again automatically.)"""
    organization.visibility = Organization.Visibility.PUBLIC
    organization.save(update_fields=["visibility"])
    event, _, (first, _second) = _full_event_with_queue(organization, places=2)
    assert cancel_event(event)[0].status_code == 200
    _hourly_job()
    assert _offered(event) == set()

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = call(client_for(organization.owner), "POST", "update_event_status", event_id=event.pk, status="open")
    assert response.status_code == 200, response.content

    assert _offered(event) == {first.pk}
