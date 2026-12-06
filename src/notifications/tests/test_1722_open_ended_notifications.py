"""Open-ended events show no end time in any notification (#1722)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives

from accounts.models import RevelUser
from common.models import SiteSettings
from events.models import Event, EventInvitation, OrganizationMember, PendingEventInvitation
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.signals.event import _detect_field_changes
from notifications.tasks import send_pending_invitation_email

pytestmark = pytest.mark.django_db


@pytest.fixture
def open_ended_event(public_event: Event) -> Event:
    public_event.is_open_ended = True
    public_event.save()
    return public_event


def test_event_open_context_has_no_end(
    open_ended_event: Event, nonmember_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The EVENT_OPEN context omits both end keys for an open-ended event."""
    OrganizationMember.objects.create(user=nonmember_user, organization=open_ended_event.organization)
    open_ended_event.status = Event.EventStatus.DRAFT
    open_ended_event.save()
    Notification.objects.all().delete()

    with patch("notifications.tasks.dispatch_notifications_batch.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            open_ended_event.status = Event.EventStatus.OPEN
            open_ended_event.save(update_fields=["status"])

    notification = Notification.objects.filter(notification_type=NotificationType.EVENT_OPEN).first()
    assert notification is not None
    assert "event_end" not in notification.context
    assert "event_end_formatted" not in notification.context


def test_event_open_context_keeps_end_for_timed_event(
    public_event: Event, nonmember_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    OrganizationMember.objects.create(user=nonmember_user, organization=public_event.organization)
    public_event.status = Event.EventStatus.DRAFT
    public_event.save()
    Notification.objects.all().delete()

    with patch("notifications.tasks.dispatch_notifications_batch.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            public_event.status = Event.EventStatus.OPEN
            public_event.save(update_fields=["status"])

    notification = Notification.objects.filter(notification_type=NotificationType.EVENT_OPEN).first()
    assert notification is not None
    assert notification.context["event_end_formatted"]


def test_invitation_context_has_no_end(
    open_ended_event: Event, nonmember_user: RevelUser, django_capture_on_commit_callbacks: t.Any
) -> None:
    Notification.objects.all().delete()
    with patch("notifications.tasks.dispatch_notifications_batch.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            EventInvitation.objects.create(event=open_ended_event, user=nonmember_user)

    notification = Notification.objects.filter(notification_type=NotificationType.INVITATION_RECEIVED).first()
    assert notification is not None
    assert "event_end" not in notification.context
    assert "event_end_formatted" not in notification.context


def test_pending_invitation_email_has_no_until_line(open_ended_event: Event, settings: t.Any) -> None:
    settings.DEFAULT_FROM_EMAIL = "Let's Revel <revel@letsrevel.io>"
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.save()
    pending = PendingEventInvitation.objects.create(event=open_ended_event, email="invitee@example.com")

    send_pending_invitation_email.apply(args=(str(pending.id),))

    msg = mail.outbox[-1]
    html = str(t.cast(EmailMultiAlternatives, msg).alternatives[0][0])
    assert "Until:" not in msg.body
    assert "Until:" not in html


def test_event_updated_ignores_end_of_open_ended_event(open_ended_event: Event) -> None:
    """Moving the internal horizon is not a user-visible change."""
    previous = {"end": open_ended_event.end, "is_open_ended": True, "start": open_ended_event.start}
    open_ended_event.end = open_ended_event.end + timedelta(hours=3)

    changed, _old, new = _detect_field_changes(open_ended_event, previous)

    assert "end" not in changed
    assert "end" not in new


def test_event_updated_reports_end_when_open_ended_is_switched_off(open_ended_event: Event) -> None:
    previous = {"end": open_ended_event.end, "is_open_ended": True, "start": open_ended_event.start}
    open_ended_event.is_open_ended = False
    open_ended_event.end = open_ended_event.start + timedelta(hours=2)

    changed, old, _new = _detect_field_changes(open_ended_event, previous)

    assert "end" in changed
    assert old["end"] is None


def test_stored_context_of_an_open_ended_event_loses_its_end_keys(open_ended_event: Event) -> None:
    """Rows created before the fix still carry an end; rendering drops it (legacy rows)."""
    from notifications.utils import _localise_event_dates

    enriched: dict[str, t.Any] = {
        "event_id": str(open_ended_event.id),
        "event_start_formatted": "old",
        "event_end": "2030-01-02T10:00:00+00:00",
        "event_end_formatted": "old end",
        "event_end_short": "old end",
    }

    _localise_event_dates(enriched)

    assert not [key for key in enriched if key.startswith("event_end")]
    assert enriched["event_start_formatted"] != "old"


def test_event_updated_reports_removal_of_a_fixed_end(public_event: Event) -> None:
    """Timed -> open-ended is visible to attendees (the end disappears); the horizon is not shown."""
    previous = {"end": public_event.end, "is_open_ended": False, "start": public_event.start}
    public_event.is_open_ended = True
    public_event.end = public_event.start + timedelta(hours=24)

    changed, old, new = _detect_field_changes(public_event, previous)

    assert "end" in changed
    assert new["end"] is None
    assert old["end"] == previous["end"]  # a datetime, formatted per recipient later, not a raw string


def test_event_updated_reports_a_new_fixed_end_on_an_open_ended_event(open_ended_event: Event) -> None:
    """Open-ended -> timed shows the new end; the old horizon is not shown."""
    previous = {"end": open_ended_event.end, "is_open_ended": True, "start": open_ended_event.start}
    open_ended_event.is_open_ended = False
    open_ended_event.end = open_ended_event.start + timedelta(hours=2)

    changed, old, new = _detect_field_changes(open_ended_event, previous)

    assert "end" in changed
    assert old["end"] is None
    assert new["end"] == open_ended_event.end


def test_event_updated_stays_silent_when_only_the_horizon_changes(open_ended_event: Event) -> None:
    """The stored end of an open-ended event is internal: editing it is not a visible change."""
    previous = {"end": open_ended_event.end, "is_open_ended": True, "start": open_ended_event.start}
    open_ended_event.end = open_ended_event.end + timedelta(hours=5)

    changed, _old, _new = _detect_field_changes(open_ended_event, previous)

    assert "end" not in changed
