"""The guest questionnaire switch in a recurring series (#2118)."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from events import schema
from events.models import Event, EventSeries
from events.service import recurrence_service

pytestmark = pytest.mark.django_db


def test_occurrence_copies_the_switch(active_series: EventSeries) -> None:
    assert active_series.template_event is not None
    Event.objects.filter(pk=active_series.template_event.pk).update(accept_guest_questionnaires=True)
    active_series.template_event.refresh_from_db()

    occurrence = recurrence_service.materialize_occurrence(active_series, timezone.now() + timedelta(days=7), index=0)

    occurrence.refresh_from_db()
    assert occurrence.accept_guest_questionnaires is True


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_template_edit_propagates_the_switch(mock_notify: object, active_series: EventSeries) -> None:
    occurrence = recurrence_service.materialize_occurrence(active_series, timezone.now() + timedelta(days=7), index=0)
    assert occurrence.accept_guest_questionnaires is False

    recurrence_service.update_template(
        active_series,
        schema.TemplateEditSchema(accept_guest_questionnaires=True),
        recurrence_service.PropagateScope.FUTURE_UNMODIFIED,
    )

    occurrence.refresh_from_db()
    assert occurrence.accept_guest_questionnaires is True
