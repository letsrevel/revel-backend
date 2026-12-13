"""Series endpoints and the org-visibility rule (#1882): generate, update-template propagation, create."""

import json
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from events.models import Event, EventSeries, Organization

from ._recurring_events_helpers import _create_recurring_event_payload, _make_series_with_future_dtstart

pytestmark = pytest.mark.django_db


def _set_org(organization: Organization, visibility: str) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=visibility)


def _org_visibility(organization: Organization) -> str:
    organization.refresh_from_db()
    return str(organization.visibility)


def _auto_publish_series(organization: Organization) -> EventSeries:
    series = _make_series_with_future_dtstart(organization)
    series.auto_publish = True
    series.save(update_fields=["auto_publish"])
    return series


def _open_occurrences(series: EventSeries, count: int = 2, visibility: str = "staff-only") -> list[Event]:
    template = series.template_event
    assert template is not None
    now = timezone.now()
    return [
        Event.objects.create(
            organization=series.organization,
            event_series=series,
            name=f"Occurrence {i}",
            slug=f"occurrence-{i}-{series.pk.hex[:6]}",
            event_type=Event.EventType.PUBLIC,
            visibility=visibility,
            status=Event.EventStatus.OPEN,
            start=now + timedelta(days=i + 1),
            end=now + timedelta(days=i + 1, hours=2),
            occurrence_index=i,
        )
        for i in range(count)
    ]


# --- create-recurring-event ---


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_create_auto_publish_series_in_staff_only_org_is_409_and_creates_nothing(
    _notify: t.Any, organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    payload = _create_recurring_event_payload()
    payload["auto_publish"] = True
    url = reverse("api:create_recurring_event", kwargs={"slug": organization.slug})

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    assert EventSeries.objects.filter(organization=organization).count() == 0
    assert Event.objects.filter(organization=organization).count() == 0


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_create_auto_publish_series_with_org_visibility_raises_the_org(
    _notify: t.Any, organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    payload = _create_recurring_event_payload()
    payload["auto_publish"] = True
    payload["event"]["org_visibility"] = "unlisted"
    url = reverse("api:create_recurring_event", kwargs={"slug": organization.slug})

    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 201, response.content
    assert _org_visibility(organization) == "unlisted"
    assert Event.objects.filter(organization=organization, status=Event.EventStatus.OPEN).exists()


# --- generate ---


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_manual_generate_in_staff_only_org_is_409(
    _notify: t.Any, organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)
    url = reverse("api:generate_series_events", kwargs={"slug": organization.slug, "series_id": str(series.id)})

    response = organization_owner_client.post(url, content_type="application/json")

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    assert Event.objects.filter(event_series=series, is_template=False).count() == 0
    assert _org_visibility(organization) == "staff-only"


@patch("notifications.service.notification_helpers.notify_series_events_generated")
def test_manual_generate_accepts_org_visibility(
    _notify: t.Any, organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    series = _auto_publish_series(organization)
    url = reverse("api:generate_series_events", kwargs={"slug": organization.slug, "series_id": str(series.id)})

    response = organization_owner_client.post(
        url, data=json.dumps({"org_visibility": "unlisted"}), content_type="application/json"
    )

    assert response.status_code == 200, response.content
    assert len(response.json()) > 0
    assert Event.objects.filter(event_series=series, is_template=False, status=Event.EventStatus.OPEN).exists()
    assert _org_visibility(organization) == "unlisted"


# --- update template + propagate ---


def _patch_template(
    client: Client, organization: Organization, series: EventSeries, body: dict[str, t.Any], scope: str
) -> t.Any:
    url = reverse("api:update_series_template", kwargs={"slug": organization.slug, "series_id": str(series.id)})
    return client.patch(f"{url}?propagate={scope}", data=json.dumps(body), content_type="application/json")


@pytest.mark.parametrize("scope", ["future_unmodified", "all_future"])
def test_propagating_a_wider_visibility_to_live_occurrences_is_409(
    organization_owner_client: Client, organization: Organization, scope: str
) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _open_occurrences(series)

    response = _patch_template(organization_owner_client, organization, series, {"visibility": "public"}, scope)

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "staff-only"
    series.refresh_from_db()
    assert series.template_event is not None
    assert series.template_event.visibility == "public"  # the helper's template was public already
    assert _org_visibility(organization) == "staff-only"


def test_propagating_with_org_visibility_updates_occurrences_and_raises_the_org(
    organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _open_occurrences(series)

    response = _patch_template(
        organization_owner_client,
        organization,
        series,
        {"visibility": "public", "org_visibility": "unlisted"},
        "all_future",
    )

    assert response.status_code == 200, response.content
    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "public"
    assert _org_visibility(organization) == "unlisted"


def test_propagate_none_does_no_check(organization_owner_client: Client, organization: Organization) -> None:
    _set_org(organization, "staff-only")
    series = _make_series_with_future_dtstart(organization)
    occurrences = _open_occurrences(series)

    response = _patch_template(organization_owner_client, organization, series, {"visibility": "public"}, "none")

    assert response.status_code == 200, response.content
    for occurrence in occurrences:
        occurrence.refresh_from_db()
        assert occurrence.visibility == "staff-only"
    assert _org_visibility(organization) == "staff-only"
