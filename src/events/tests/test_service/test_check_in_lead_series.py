"""The check-in lead time in duplicates, generated occurrences and series template edits (#1996)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import Event, EventSeries, Organization, TicketTier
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
    "before_start", [2 * HOUR, HOUR, timedelta(minutes=30)], ids=["old-empty", "old-equal", "ordinary"]
)
def test_duplicate_copies_the_window_unchanged(event: Event, before_start: timedelta) -> None:
    """Also an old empty window: a tier with its own opening can still use that closing time."""
    TicketTier.objects.create(event=event, name="Early", check_in_opens_offset=-3 * HOUR)
    _update(event, check_in_lead_minutes=60, check_in_ends_at=event.start - before_start)
    new_start = event.start + timedelta(days=7)

    copy = duplicate_event(event, new_name="Next week", new_start=new_start)

    assert copy.check_in_lead_minutes == 60
    assert copy.check_in_ends_at == new_start - before_start
    assert copy.ticket_tiers.get(name="Early").effective_check_in_window() == (
        new_start - 3 * HOUR,
        new_start - before_start,
    )


def test_duplicate_copies_a_tier_with_an_old_empty_window(event: Event) -> None:
    tier = TicketTier.objects.create(event=event, name="Early")
    TicketTier.objects.filter(pk=tier.pk).update(check_in_closes_offset=-2 * HOUR)

    copy = duplicate_event(event, new_name="Next week", new_start=event.start + timedelta(days=7))

    assert copy.ticket_tiers.get(name="Early").check_in_closes_offset == -2 * HOUR


def test_validation_is_back_after_a_copy(event: Event) -> None:
    duplicate_event(event, new_name="Next week", new_start=event.start + timedelta(days=7))

    event.check_in_ends_at = event.start - 2 * HOUR
    with pytest.raises(ValidationError):
        event.save()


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
    assert {e.check_in_ends_at and e.start - e.check_in_ends_at for e in created} == {
        4 * HOUR if old_empty_window else None
    }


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


def test_template_edit_ignores_an_occurrence_that_was_already_empty(
    organization_owner_client: Client, organization: Organization
) -> None:
    series, events = _series_with_occurrences(organization)
    _update(events[0], check_in_ends_at=events[0].start - 2 * HOUR)

    response = _patch_template(organization_owner_client, series, 90, "all_future")

    assert response.status_code == 200, response.content
    assert set(_leads(series, events)[1]) == {90}


def test_propagation_locks_the_occurrences_before_it_checks_them(organization: Organization) -> None:
    """A closing time that commits at the same moment must be part of the check."""
    series, events = _series_with_occurrences(organization)

    with CaptureQueriesContext(connection) as captured:
        recurrence_service.propagate_template_changes(
            series, {"check_in_lead_minutes": 90}, scope=recurrence_service.PropagateScope.FUTURE_UNMODIFIED
        )

    sql = [query["sql"] for query in captured.captured_queries]
    first_write = next(i for i, q in enumerate(sql) if q.startswith('UPDATE "events_event"'))
    locks = [q for q in sql[:first_write] if q.startswith("SELECT") and q.endswith("FOR NO KEY UPDATE")]
    assert len(locks) == 1
    assert '"events_event"."is_modified"' in locks[0].split(" WHERE ")[1]
