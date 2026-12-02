"""Tests for the first-event-published milestone signal."""

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events.models import Event, Organization, OrganizationMilestone
from events.suppression import suppress_event_notifications, suppress_outbound_events
from webhooks.models import OutboundEvent

pytestmark = pytest.mark.django_db

KIND = OrganizationMilestone.Kind.FIRST_EVENT_PUBLISHED


def _outbox() -> QuerySet[OutboundEvent]:
    return OutboundEvent.objects.filter(type="organization.first_event_published")


def _milestones(org: Organization) -> int:
    return OrganizationMilestone.objects.filter(organization=org, kind=KIND).count()


def _make(org: Organization, slug: str, status: str = Event.EventStatus.DRAFT) -> Event:
    return Event.objects.create(
        organization=org,
        name=slug,
        slug=slug,
        event_type=Event.EventType.PRIVATE,
        visibility=Event.Visibility.PRIVATE,
        max_attendees=10,
        start=timezone.now(),
        status=status,
    )


def test_draft_then_open_emits_once(organization: Organization) -> None:
    """A draft emits nothing. Opening it records the milestone and emits one event."""
    event = _make(organization, "e1")
    assert _outbox().count() == 0
    assert _milestones(organization) == 0

    event.status = Event.EventStatus.OPEN
    event.save()

    assert _milestones(organization) == 1
    outbox = _outbox()
    assert outbox.count() == 1
    assert str(event.id) in str(outbox.first().payload)  # type: ignore[union-attr]


def test_created_open_emits(organization: Organization) -> None:
    _make(organization, "e1", Event.EventStatus.OPEN)
    assert _outbox().count() == 1
    assert _milestones(organization) == 1


def test_second_event_emits_nothing(organization: Organization) -> None:
    _make(organization, "e1", Event.EventStatus.OPEN)
    second = _make(organization, "e2")
    second.status = Event.EventStatus.OPEN
    second.save()
    _make(organization, "e3", Event.EventStatus.OPEN)
    assert _outbox().count() == 1


def test_reopen_emits_nothing(organization: Organization) -> None:
    event = _make(organization, "e1", Event.EventStatus.OPEN)
    for status in (Event.EventStatus.CLOSED, Event.EventStatus.OPEN):
        event.status = status
        event.save()
    assert _outbox().count() == 1


def test_existing_milestone_emits_nothing(organization: Organization) -> None:
    """An organization with a backfilled milestone emits nothing."""
    OrganizationMilestone.record(organization, KIND)
    _make(organization, "e1", Event.EventStatus.OPEN)
    assert _outbox().count() == 0


def test_emits_under_event_notification_suppression(organization: Organization) -> None:
    with suppress_event_notifications():
        event = _make(organization, "e1")
        event.status = Event.EventStatus.OPEN
        event.save()
    assert _outbox().count() == 1


def test_outbound_suppression_records_milestone_only(organization: Organization) -> None:
    with suppress_outbound_events():
        _make(organization, "e1", Event.EventStatus.OPEN)
    assert _milestones(organization) == 1
    assert _outbox().count() == 0


def test_save_without_status_change_does_nothing(organization: Organization) -> None:
    event = _make(organization, "e1", Event.EventStatus.OPEN)
    event.name = "renamed"
    event.save()
    event.save(update_fields=["name"])
    assert _outbox().count() == 1
    assert _milestones(organization) == 1


def test_update_fields_without_status_ignored(organization: Organization) -> None:
    """An in-memory OPEN status that is not saved does not count."""
    event = _make(organization, "e1")
    event.status = Event.EventStatus.OPEN
    event.save(update_fields=["name"])
    assert _milestones(organization) == 0


def test_draft_save_skips_milestone_queries(organization: Organization) -> None:
    """A draft save does not touch the milestone table."""
    event = _make(organization, "e1")
    event.name = "renamed"
    with CaptureQueriesContext(connection) as ctx:
        event.save()
    assert not [q for q in ctx.captured_queries if "milestone" in q["sql"]]
