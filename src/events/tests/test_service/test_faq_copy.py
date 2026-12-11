"""FAQ copy rules (#1801): duplicate and occurrence generation copy ``faq``; template edits never propagate it."""

import typing as t
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from events.models import Event, EventSeries
from events.service import recurrence_service
from events.service.duplication import duplicate_event
from events.service.recurrence_service import PropagateScope

pytestmark = pytest.mark.django_db

FAQ = [{"question": "Is there parking?", "answer": "Yes."}, {"question": "Dress code?", "answer": "**None**."}]


def test_duplicate_event_copies_faq(event: Event) -> None:
    event.faq = FAQ
    event.save(update_fields=["faq", "updated_at"])

    copy = duplicate_event(event, "Copy", event.start + timedelta(days=7))

    copy.refresh_from_db()
    assert copy.faq == FAQ


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_materialized_occurrence_copies_template_faq(mock_notify: t.Any, active_series: EventSeries) -> None:
    template = active_series.template_event
    assert template is not None
    template.faq = FAQ
    template.save(update_fields=["faq", "updated_at"])

    occurrence = recurrence_service.materialize_occurrence(
        active_series, timezone.make_aware(datetime(2026, 4, 13, 10, 0)), index=0
    )

    occurrence.refresh_from_db()
    assert occurrence.faq == FAQ


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_template_faq_change_is_not_propagated(mock_notify: t.Any, active_series: EventSeries) -> None:
    occurrence = recurrence_service.materialize_occurrence(active_series, timezone.now() + timedelta(days=7), index=0)

    count = recurrence_service.propagate_template_changes(
        series=active_series, changed_fields={"faq": FAQ}, scope=PropagateScope.ALL_FUTURE
    )

    occurrence.refresh_from_db()
    assert count == 0
    assert occurrence.faq == []
