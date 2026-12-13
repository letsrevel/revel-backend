"""``build_attendee_visibility_flags`` locks the event row only, never the organization (#1882).

The lock order is Organization -> EventSeries -> Event. A publish holds the organization and then locks the
event. If the task locked the joined organization row too (a bare ``select_for_update()`` over
``with_organization()``), it would take the two locks in the opposite order and could deadlock with a publish.
"""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events.models import Event
from events.tasks.attendees import build_attendee_visibility_flags

pytestmark = pytest.mark.django_db


def test_the_locking_select_locks_the_event_table_only(event: Event) -> None:
    with CaptureQueriesContext(connection) as queries:
        build_attendee_visibility_flags(str(event.id))

    locking = [q["sql"] for q in queries.captured_queries if " FOR " in q["sql"] and 'FROM "events_event"' in q["sql"]]
    assert locking, "expected the task to run a locking SELECT on events_event"
    sql = locking[0]
    assert re.search(r'FOR UPDATE OF "events_event"(?!\s*,)', sql), sql
    assert not re.search(r'FOR UPDATE OF [^;]*"events_organization"', sql), sql
