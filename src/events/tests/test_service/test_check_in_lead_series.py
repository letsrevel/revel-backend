"""The check-in lead time in duplicates, generated occurrences and series template edits (#1996)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization
from events.service import recurrence_service
from events.service.duplication import duplicate_event
from events.tests.test_controllers.test_organization_admin._recurring_events_helpers import (
    _make_series_with_future_dtstart,
)

pytestmark = pytest.mark.django_db

HOUR = timedelta(hours=1)


@pytest.fixture
def organization_owner_client(organization_owner_user: RevelUser) -> Client:
    refresh = RefreshToken.for_user(organization_owner_user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")  # type: ignore[attr-defined]


def _update(event: Event, **values: t.Any) -> None:
    Event.objects.filter(pk=event.pk).update(**values)
    event.refresh_from_db()


@pytest.mark.parametrize(
    "before_start,copied",
    [(2 * HOUR, None), (HOUR, None), (timedelta(minutes=30), timedelta(minutes=30))],
    ids=["old-empty", "old-equal", "ordinary"],
)
def test_duplicate_copies_lead_and_closing(event: Event, before_start: timedelta, copied: timedelta | None) -> None:
    _update(event, check_in_lead_minutes=60, check_in_ends_at=event.start - before_start)
    new_start = event.start + timedelta(days=7)

    copy = duplicate_event(event, new_name="Next week", new_start=new_start)

    assert copy.check_in_lead_minutes == 60
    assert copy.check_in_ends_at == (new_start - copied if copied else None)


def test_duplicate_copies_a_custom_lead(event: Event) -> None:
    _update(event, check_in_lead_minutes=135)

    copy = duplicate_event(event, new_name="Next week", new_start=event.start + timedelta(days=7))

    assert copy.check_in_lead_minutes == 135


@pytest.mark.parametrize("old_empty_window", [False, True])
def test_generated_occurrences_get_the_template_lead(organization: Organization, old_empty_window: bool) -> None:
    series = _make_series_with_future_dtstart(organization)
    template = t.cast(Event, series.template_event)
    values: dict[str, t.Any] = {"check_in_lead_minutes": 135}
    if old_empty_window:
        values["check_in_ends_at"] = template.start - 4 * HOUR
    _update(template, **values)
    series.refresh_from_db()

    created = recurrence_service.generate_series_events(series)

    assert created
    assert {e.check_in_lead_minutes for e in created} == {135}
    assert {e.check_in_ends_at for e in created} == {None}


def _series_with_occurrences(organization: Organization) -> tuple[EventSeries, list[Event]]:
    series = _make_series_with_future_dtstart(organization)
    created = recurrence_service.generate_series_events(series)
    assert len(created) >= 3
    return series, sorted(created, key=lambda e: e.start)


def _patch_template(client: Client, series: EventSeries, lead: int | None, propagate: str) -> t.Any:
    url = reverse("api:update_series_template", kwargs={"slug": series.organization.slug, "series_id": str(series.id)})
    return client.patch(
        f"{url}?propagate={propagate}",
        data=json.dumps({"check_in_lead_minutes": lead}),
        content_type="application/json",
    )


def _leads(series: EventSeries, events: list[Event]) -> tuple[int, list[int]]:
    template = t.cast(Event, series.template_event)
    template.refresh_from_db()
    for event in events:
        event.refresh_from_db()
    return template.check_in_lead_minutes, [e.check_in_lead_minutes for e in events]


@pytest.mark.parametrize("propagate,modified_lead", [("future_unmodified", 60), ("all_future", 120), ("none", 60)])
def test_template_edit_propagates_the_lead(
    organization_owner_client: Client, organization: Organization, propagate: str, modified_lead: int
) -> None:
    series, events = _series_with_occurrences(organization)
    _update(events[0], is_modified=True)

    response = _patch_template(organization_owner_client, series, 120, propagate)

    assert response.status_code == 200, response.content
    template_lead, leads = _leads(series, events)
    others = 60 if propagate == "none" else 120
    assert template_lead == 120
    assert leads == [modified_lead] + [others] * (len(events) - 1)


@pytest.mark.parametrize("lead,status", [(0, 200), (1440, 200), (-1, 422), (1441, 422), (None, 400)])
def test_template_edit_lead_limits(
    organization_owner_client: Client, organization: Organization, lead: int | None, status: int
) -> None:
    series = _make_series_with_future_dtstart(organization)

    response = _patch_template(organization_owner_client, series, lead, "none")

    assert response.status_code == status, response.content
    assert _leads(series, [])[0] == (lead if status == 200 else 60)


@pytest.mark.parametrize("bad_index", [0, -1], ids=["first", "last"])
def test_template_edit_that_empties_an_occurrence_writes_nothing(
    organization_owner_client: Client, organization: Organization, bad_index: int
) -> None:
    series, events = _series_with_occurrences(organization)
    bad = events[bad_index]
    bad.check_in_ends_at = bad.start - timedelta(minutes=30)
    bad.save()

    response = _patch_template(organization_owner_client, series, 15, "all_future")

    assert response.status_code == 400, response.content
    assert "check_in_ends_at" in response.json()["errors"]
    template_lead, leads = _leads(series, events)
    assert template_lead == 60
    assert set(leads) == {60}
