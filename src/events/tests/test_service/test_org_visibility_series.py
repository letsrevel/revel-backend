"""Series generation, creation and template propagation under the org-visibility rule (#1882)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from events.exceptions import OrgVisibilityChangeNotPermittedError, OrgVisibilityTooLowError
from events.models import Event, EventSeries, Organization, RecurrenceRule
from events.schema import TemplateEditSchema
from events.service import recurrence_service
from events.service.recurrence_service import PropagateScope
from events.tests.test_controllers.test_organization_admin._recurring_events_helpers import (
    _make_series_with_future_dtstart,
)

pytestmark = pytest.mark.django_db

Visibility = Organization.Visibility


def _set_org(organization: Organization, visibility: str) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=visibility)


def _org_visibility(organization: Organization) -> str:
    organization.refresh_from_db()
    return str(organization.visibility)


def _create_kwargs(**overrides: t.Any) -> dict[str, t.Any]:
    dtstart = timezone.now() + timedelta(days=1)
    kwargs: dict[str, t.Any] = {
        "recurrence_data": {
            "frequency": RecurrenceRule.Frequency.WEEKLY,
            "interval": 1,
            "weekdays": [dtstart.weekday()],
            "dtstart": dtstart,
        },
        "series_name": "Org visibility series",
        "series_description": None,
        "auto_publish": True,
        "generation_window_weeks": 3,
        "event_data": {
            "name": "Template",
            "start": dtstart,
            "end": dtstart + timedelta(hours=2),
            "status": Event.EventStatus.DRAFT,
            "visibility": Event.Visibility.PUBLIC,
            "event_type": Event.EventType.PUBLIC,
        },
    }
    kwargs.update(overrides)
    return kwargs


def _auto_publish_series(organization: Organization) -> EventSeries:
    series = _make_series_with_future_dtstart(organization)
    series.auto_publish = True
    series.save(update_fields=["auto_publish"])
    return series


@pytest.fixture(autouse=True)
def _no_notifications() -> t.Iterator[None]:
    with patch("notifications.service.notification_helpers.notify_series_events_generated"):
        yield


# --- create_recurring_event_series ---


def test_create_auto_publish_in_staff_only_org_raises_and_creates_nothing(organization: Organization) -> None:
    _set_org(organization, "staff-only")

    with pytest.raises(OrgVisibilityTooLowError) as excinfo:
        recurrence_service.create_recurring_event_series(organization, **_create_kwargs())

    assert excinfo.value.required_min == Visibility.UNLISTED
    assert excinfo.value.current == Visibility.STAFF_ONLY
    assert EventSeries.objects.filter(organization=organization).count() == 0
    assert Event.objects.filter(organization=organization).count() == 0
    assert RecurrenceRule.objects.count() == 0


def test_create_auto_publish_with_target_opens_occurrences_and_raises_org(organization: Organization) -> None:
    _set_org(organization, "staff-only")

    series = recurrence_service.create_recurring_event_series(
        organization, **_create_kwargs(), org_visibility_target=Visibility.UNLISTED, can_change_org=True
    )

    occurrences = Event.objects.filter(event_series=series, is_template=False)
    assert occurrences.count() > 0
    assert set(occurrences.values_list("status", flat=True)) == {Event.EventStatus.OPEN}
    assert _org_visibility(organization) == "unlisted"


def test_create_without_auto_publish_needs_no_check(organization: Organization) -> None:
    _set_org(organization, "staff-only")

    series = recurrence_service.create_recurring_event_series(organization, **_create_kwargs(auto_publish=False))

    occurrences = Event.objects.filter(event_series=series, is_template=False)
    assert occurrences.count() > 0
    assert set(occurrences.values_list("status", flat=True)) == {Event.EventStatus.DRAFT}
    assert _org_visibility(organization) == "staff-only"


# --- generate_series_events ---


def test_beat_generation_creates_drafts_and_logs_when_the_org_is_too_low(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)

    with capture_logs() as logs:
        created = recurrence_service.generate_series_events(series)

    assert created
    assert {event.status for event in created} == {Event.EventStatus.DRAFT}
    assert {e["event"] for e in logs} >= {"series_auto_publish_blocked_by_org_visibility"}
    blocked = next(e for e in logs if e["event"] == "series_auto_publish_blocked_by_org_visibility")
    assert blocked["log_level"] == "warning"
    assert blocked["series_id"] == str(series.id)
    assert _org_visibility(organization) == "staff-only"


def test_beat_generation_opens_occurrences_when_the_org_is_visible_enough(organization: Organization) -> None:
    _set_org(organization, "unlisted")
    series = _auto_publish_series(organization)

    created = recurrence_service.generate_series_events(series)

    assert created
    assert {event.status for event in created} == {Event.EventStatus.OPEN}


def test_on_low_org_raise_raises_and_creates_nothing(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)

    with pytest.raises(OrgVisibilityTooLowError):
        recurrence_service.generate_series_events(series, on_low_org="raise")

    assert Event.objects.filter(event_series=series, is_template=False).count() == 0
    series.refresh_from_db()
    assert series.last_generated_until is None


def test_target_raises_the_org_and_opens_occurrences(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)

    created = recurrence_service.generate_series_events(
        series, org_visibility_target=Visibility.PUBLIC, on_low_org="raise", can_change_org=True
    )

    assert {event.status for event in created} == {Event.EventStatus.OPEN}
    assert _org_visibility(organization) == "public"


def test_series_without_auto_publish_needs_no_check_when_generating(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)

    with capture_logs() as logs:
        created = recurrence_service.generate_series_events(series, on_low_org="raise")

    assert {event.status for event in created} == {Event.EventStatus.DRAFT}
    assert not [e for e in logs if e["event"] == "series_auto_publish_blocked_by_org_visibility"]


def test_members_only_template_allows_a_members_only_target(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)
    template = series.template_event
    assert template is not None
    Event.objects.filter(pk=template.pk).update(visibility="members-only")
    series.refresh_from_db()

    created = recurrence_service.generate_series_events(
        series, org_visibility_target=Visibility.MEMBERS_ONLY, on_low_org="raise", can_change_org=True
    )

    assert {event.status for event in created} == {Event.EventStatus.OPEN}
    assert _org_visibility(organization) == "members-only"


# --- update_template / propagate_template_changes ---


def _live_occurrences(series: EventSeries, visibility: str = "staff-only") -> list[Event]:
    now = timezone.now()
    return [
        Event.objects.create(
            organization=series.organization,
            event_series=series,
            name=f"Occurrence {i}",
            slug=f"occ-{i}-{series.pk.hex[:6]}",
            event_type=Event.EventType.PUBLIC,
            visibility=visibility,
            status=Event.EventStatus.OPEN,
            start=now + timedelta(days=i + 1),
            end=now + timedelta(days=i + 1, hours=2),
            occurrence_index=i,
        )
        for i in range(2)
    ]


def test_update_template_raises_when_propagation_widens_live_occurrences(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _live_occurrences(series)

    with pytest.raises(OrgVisibilityTooLowError):
        recurrence_service.update_template(
            series, TemplateEditSchema(visibility=Event.Visibility.PUBLIC), scope=PropagateScope.ALL_FUTURE
        )

    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "staff-only"
    assert _org_visibility(organization) == "staff-only"


def test_update_template_with_target_propagates_and_raises_org(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _live_occurrences(series)

    recurrence_service.update_template(
        series,
        TemplateEditSchema(visibility=Event.Visibility.PUBLIC, org_visibility=Visibility.UNLISTED),
        scope=PropagateScope.ALL_FUTURE,
        can_change_org=True,
    )

    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "public"
    assert _org_visibility(organization) == "unlisted"


def test_update_template_with_scope_none_does_no_check(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _live_occurrences(series)

    recurrence_service.update_template(
        series, TemplateEditSchema(visibility=Event.Visibility.PUBLIC), scope=PropagateScope.NONE
    )

    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "staff-only"
    assert _org_visibility(organization) == "staff-only"


def test_update_template_without_visibility_in_payload_does_no_check(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    _live_occurrences(series, visibility="public")

    recurrence_service.update_template(
        series, TemplateEditSchema(description="New text"), scope=PropagateScope.ALL_FUTURE
    )

    assert _org_visibility(organization) == "staff-only"


def test_target_without_can_change_org_is_refused_and_creates_nothing(organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)

    with pytest.raises(OrgVisibilityChangeNotPermittedError):
        recurrence_service.generate_series_events(series, org_visibility_target=Visibility.UNLISTED, on_low_org="raise")

    assert Event.objects.filter(event_series=series, is_template=False).count() == 0
    assert _org_visibility(organization) == "staff-only"
