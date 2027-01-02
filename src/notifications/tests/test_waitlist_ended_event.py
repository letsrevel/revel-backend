"""An ended event has no place to give to its waitlist (#2100)."""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Event, EventRSVP, EventWaitList, Organization, Ticket, TicketTier
from notifications.enums import NotificationType
from notifications.models import Notification

pytestmark = pytest.mark.django_db


def _full_event(organization: Organization, requires_ticket: bool) -> Event:
    """An upcoming public event with one place and an open waitlist without a time window."""
    start = timezone.now() + timedelta(days=5)
    return Event.objects.create(
        organization=organization,
        name="Full event",
        start=start,
        end=start + timedelta(hours=2),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        requires_ticket=requires_ticket,
        max_attendees=1,
        waitlist_open=True,
    )


def _delete_ticket(ticket: Ticket) -> None:
    ticket.delete()


def _cancel_ticket(ticket: Ticket) -> None:
    ticket.status = Ticket.TicketStatus.CANCELLED
    ticket.save()


def _delete_rsvp(rsvp: EventRSVP) -> None:
    rsvp.delete()


def _say_no(rsvp: EventRSVP) -> None:
    rsvp.status = EventRSVP.RsvpStatus.NO
    rsvp.save()


@pytest.mark.parametrize("ended", [False, True], ids=["upcoming", "ended"])
@pytest.mark.parametrize("free_the_place", [_delete_ticket, _cancel_ticket, _delete_rsvp, _say_no])
def test_only_an_upcoming_event_tells_its_waitlist_about_a_free_place(
    organization: Organization,
    revel_user_factory: RevelUserFactory,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    free_the_place: t.Callable[[t.Any], None],
    ended: bool,
) -> None:
    attendee: RevelUser = revel_user_factory.create_user(username="in@example.com", email="in@example.com")
    waiting = revel_user_factory.create_user(username="wait@example.com", email="wait@example.com")
    by_ticket = free_the_place in (_delete_ticket, _cancel_ticket)
    event = _full_event(organization, by_ticket)
    holding: Ticket | EventRSVP
    with django_capture_on_commit_callbacks(execute=True):
        if by_ticket:
            tier = TicketTier.objects.create(event=event, name="Online", price=10)
            holding = Ticket.objects.create(
                event=event, tier=tier, user=attendee, guest_name="Guest", status=Ticket.TicketStatus.ACTIVE
            )
        else:
            holding = EventRSVP.objects.create(event=event, user=attendee, status=EventRSVP.RsvpStatus.YES)
    EventWaitList.objects.create(event=event, user=waiting)
    if ended:
        end = timezone.now() - timedelta(days=130)
        Event.objects.filter(pk=event.pk).update(start=end - timedelta(hours=2), end=end)
        holding = type(holding)._default_manager.get(pk=holding.pk)  # it must not keep the old event

    with django_capture_on_commit_callbacks(execute=True):
        free_the_place(holding)

    notices = Notification.objects.filter(notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE)
    assert list(notices.values_list("user_id", flat=True)) == ([] if ended else [waiting.pk])
