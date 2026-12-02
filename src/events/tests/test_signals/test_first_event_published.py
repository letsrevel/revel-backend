"""Tests for the first-event-published milestone signal."""

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events.models import Event, Organization, OrganizationMilestone
from events.signals.event import capture_first_publish_candidate, handle_first_event_published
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


def _raw_open_event(org: Organization) -> Event:
    return Event(
        organization=org,
        name="raw",
        slug="raw",
        event_type=Event.EventType.PRIVATE,
        visibility=Event.Visibility.PRIVATE,
        start=timezone.now(),
        status=Event.EventStatus.OPEN,
    )


def test_fixture_load_is_not_a_publish_candidate(organization: Organization) -> None:
    """A raw pre_save (loaddata) of a new OPEN event does not flag it."""
    event = _raw_open_event(organization)

    capture_first_publish_candidate(Event, event, raw=True)

    assert event._first_publish_candidate is False  # type: ignore[attr-defined]


def test_fixture_load_records_nothing_even_when_flagged(organization: Organization) -> None:
    """A raw post_save records no milestone and emits no event, even for a flagged instance."""
    event = _raw_open_event(organization)
    event._first_publish_candidate = True  # type: ignore[attr-defined]

    handle_first_event_published(Event, event, created=True, raw=True)

    assert _milestones(organization) == 0
    assert _outbox().count() == 0


def _status_reads(ctx: CaptureQueriesContext) -> list[str]:
    """The old-status reads: SELECTs from the event table that read the status but not the full row."""
    selects = [
        q["sql"].split(" FROM ")[0] for q in ctx.captured_queries if q["sql"].startswith('SELECT "events_event"')
    ]
    return [cols[:80] for cols in selects if '"events_event"."status"' in cols and '"events_event"."name"' not in cols]


def test_one_status_read_for_each_save_of_an_existing_event(organization: Organization) -> None:
    """The old status is read once: the follower capture and the milestone share it."""
    event = _make(organization, "e1")
    event.status = Event.EventStatus.OPEN
    with CaptureQueriesContext(connection) as ctx:
        event.save()
    reads = _status_reads(ctx)
    assert len(reads) == 1, reads
    assert _milestones(organization) == 1


def test_suppressed_save_still_records_the_milestone_with_one_status_read(organization: Organization) -> None:
    event = _make(organization, "e1")
    event.status = Event.EventStatus.OPEN
    with suppress_event_notifications(), CaptureQueriesContext(connection) as ctx:
        event.save()
    reads = _status_reads(ctx)
    assert len(reads) == 1, reads
    assert _milestones(organization) == 1
