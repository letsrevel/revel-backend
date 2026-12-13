"""Series locks lock the series row only, never the organization row (#1882).

``EventSeries.Meta.ordering`` joins the organization. A series lock without ``of=("self",)`` would also lock the
organization row in the same scan, against the lock order Organization -> EventSeries -> Event that the
org-visibility paths follow, and could deadlock with them.
"""

import datetime
import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events.models import EventSeries, Organization
from events.service import recurrence_service

pytestmark = pytest.mark.django_db


def _series_locks(queries: CaptureQueriesContext) -> list[str]:
    return [
        q["sql"]
        for q in queries.captured_queries
        if " FOR NO KEY UPDATE" in q["sql"] and 'FROM "events_eventseries"' in q["sql"]
    ]


def _assert_series_row_only(sql: str) -> None:
    assert re.search(r'FOR NO KEY UPDATE OF "events_eventseries"(?!\s*,)', sql), sql
    assert '"events_organization"' not in sql.split("FOR NO KEY UPDATE", 1)[1], sql


def test_cancel_occurrence_locks_the_series_row_only(organization: Organization) -> None:
    series = EventSeries.objects.create(organization=organization, name="Weekly", slug="weekly")

    with CaptureQueriesContext(connection) as queries:
        recurrence_service.cancel_occurrence(series, timezone.now() + datetime.timedelta(days=7))

    locks = _series_locks(queries)
    assert locks, "expected a locking SELECT on events_eventseries"
    _assert_series_row_only(locks[0])


def test_series_delete_locks_the_series_row_only(organization: Organization) -> None:
    """Both locks of a delete: ``EventSeries.delete`` and the image-path lock of the mixin."""
    series = EventSeries.objects.create(organization=organization, name="Weekly", slug="weekly")

    with CaptureQueriesContext(connection) as queries:
        series.delete()

    locks = _series_locks(queries)
    assert locks, "expected a locking SELECT on events_eventseries"
    for sql in locks:
        _assert_series_row_only(sql)
