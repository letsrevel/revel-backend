"""A row deleted between its load and its locked re-read answers 404, not 500 (#1644).

Each test deletes the row after the caller loaded it, then calls the service with the stale instance. This is what a
concurrent delete that commits before the lock does. The locked re-read raises ``Http404``, which the API answers with
its static "Not found." body.
"""

import pytest
from django.http import Http404
from django.utils import timezone

from events.models import Announcement, Event, EventSeries, Organization
from events.service import announcement_service, recurrence_service
from events.service.duplication import duplicate_event

pytestmark = pytest.mark.django_db


def _delete_series(series: EventSeries) -> None:
    """Delete the series row but keep the caller's in-memory instance, which still names its rule and template."""
    EventSeries.objects.filter(pk=series.pk).update(template_event=None)  # the template event protects the series
    Event.objects.filter(event_series=series).delete()
    EventSeries.objects.filter(pk=series.pk).delete()


def test_a_deleted_announcement_is_not_sent(organization: Organization) -> None:
    announcement = Announcement.objects.create(
        organization=organization, title="Hello", body="World", created_by=organization.owner
    )
    Announcement.objects.filter(pk=announcement.pk).delete()

    with pytest.raises(Http404):
        announcement_service.send_announcement(announcement)


def test_a_deleted_series_generates_no_events(active_series: EventSeries) -> None:
    _delete_series(active_series)

    with pytest.raises(Http404):
        recurrence_service.generate_series_events(active_series)


def test_a_deleted_series_cancels_no_occurrence(active_series: EventSeries) -> None:
    _delete_series(active_series)

    with pytest.raises(Http404):
        recurrence_service.cancel_occurrence(active_series, timezone.now())


def test_a_deleted_template_event_is_not_duplicated(event: Event) -> None:
    Event.objects.filter(pk=event.pk).delete()

    with pytest.raises(Http404):
        duplicate_event(event, "Copy", event.start)
