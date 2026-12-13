"""``org_visibility`` needs the right to edit the organization settings (#1882).

A staff member with the event permission but not ``edit_organization`` gets a 409 with ``can_change_org``
false, and a 403 ``org_visibility_change_not_permitted`` when they send ``org_visibility`` anyway. The owner
gets ``can_change_org`` true. The org stays unchanged in every refused request.
"""

import json
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from events.models import Event, EventSeries, Organization, OrganizationStaff, PermissionMap, PermissionsSchema
from events.tests.test_controllers.test_organization_admin._recurring_events_helpers import (
    _create_recurring_event_payload,
    _make_series_with_future_dtstart,
)

pytestmark = pytest.mark.django_db

Case = t.Callable[[Client, Organization, Event, bool], t.Any]


@pytest.fixture(autouse=True)
def _no_notifications() -> t.Iterator[None]:
    with patch("notifications.service.notification_helpers.notify_series_events_generated"):
        yield


@pytest.fixture(autouse=True)
def _staff_only_org(organization: Organization) -> None:
    """Set the visibility explicitly: the ORM default is not the point of these tests."""
    Organization.objects.filter(pk=organization.pk).update(visibility="staff-only")


@pytest.fixture
def staff_without_org_edit(staff_member: OrganizationStaff) -> OrganizationStaff:
    """Staff with every event and series permission, but not ``edit_organization``."""
    perms = PermissionMap(
        create_event=True,
        create_event_series=True,
        edit_event_series=True,
        edit_event=True,
        manage_event=True,
        edit_organization=False,
    )
    staff_member.permissions = PermissionsSchema(default=perms).model_dump(mode="json")
    staff_member.save()
    return staff_member


def _post(client: Client, url: str, body: dict[str, t.Any] | None) -> t.Any:
    return client.post(url, data=json.dumps(body or {}), content_type="application/json")


def _prepare_draft(event: Event) -> None:
    now = timezone.now()
    Event.objects.filter(pk=event.pk).update(
        status="draft", visibility="public", start=now + timedelta(days=1), end=now + timedelta(days=2)
    )


def _status(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    _prepare_draft(event)
    url = reverse("api:update_event_status", kwargs={"event_id": event.pk, "status": "open"})
    return _post(client, url, {"org_visibility": "unlisted"} if with_field else None)


def _create(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    start = timezone.now() + timedelta(days=3)
    body: dict[str, t.Any] = {
        "name": "New",
        "start": start.isoformat(),
        "end": (start + timedelta(hours=2)).isoformat(),
        "event_type": "public",
        "visibility": "public",
        "status": "open",
    }
    if with_field:
        body["org_visibility"] = "unlisted"
    return _post(client, reverse("api:create_event", kwargs={"slug": organization.slug}), body)


def _edit(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    Event.objects.filter(pk=event.pk).update(status="open", visibility="staff-only")
    body: dict[str, t.Any] = {"visibility": "public"}
    if with_field:
        body["org_visibility"] = "unlisted"
    return client.put(
        reverse("api:edit_event", kwargs={"event_id": event.pk}), data=json.dumps(body), content_type="application/json"
    )


def _create_recurring(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    payload = _create_recurring_event_payload()
    payload["auto_publish"] = True
    if with_field:
        payload["event"]["org_visibility"] = "unlisted"
    return _post(client, reverse("api:create_recurring_event", kwargs={"slug": organization.slug}), payload)


def _auto_publish_series(organization: Organization) -> EventSeries:
    series = _make_series_with_future_dtstart(organization)
    series.auto_publish = True
    series.save(update_fields=["auto_publish"])
    return series


def _generate(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    series = _auto_publish_series(organization)
    url = reverse("api:generate_series_events", kwargs={"slug": organization.slug, "series_id": str(series.id)})
    return _post(client, url, {"org_visibility": "unlisted"} if with_field else None)


def _template(client: Client, organization: Organization, event: Event, with_field: bool) -> t.Any:
    series = _make_series_with_future_dtstart(organization)
    now = timezone.now()
    Event.objects.create(
        organization=organization,
        event_series=series,
        name="Occ",
        slug=f"occ-{series.pk.hex[:6]}",
        event_type=Event.EventType.PUBLIC,
        visibility="staff-only",
        status=Event.EventStatus.OPEN,
        start=now + timedelta(days=1),
        end=now + timedelta(days=1, hours=2),
        occurrence_index=0,
    )
    body: dict[str, t.Any] = {"visibility": "public"}
    if with_field:
        body["org_visibility"] = "unlisted"
    url = reverse("api:update_series_template", kwargs={"slug": organization.slug, "series_id": str(series.id)})
    return client.patch(f"{url}?propagate=all_future", data=json.dumps(body), content_type="application/json")


CASES = pytest.mark.parametrize(
    "case",
    [_status, _create, _edit, _create_recurring, _generate, _template],
    ids=["status", "create-event", "edit-event", "create-recurring", "generate", "template-patch"],
)


@CASES
def test_staff_without_org_edit_gets_409_with_can_change_org_false(
    organization_staff_client: Client,
    staff_without_org_edit: OrganizationStaff,
    organization: Organization,
    event: Event,
    case: Case,
) -> None:
    response = case(organization_staff_client, organization, event, False)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["code"] == "org_visibility_too_low"
    assert body["can_change_org"] is False
    organization.refresh_from_db()
    assert organization.visibility == "staff-only"


@CASES
def test_staff_without_org_edit_sending_org_visibility_gets_403(
    organization_staff_client: Client,
    staff_without_org_edit: OrganizationStaff,
    organization: Organization,
    event: Event,
    case: Case,
) -> None:
    response = case(organization_staff_client, organization, event, True)

    assert response.status_code == 403, response.content
    assert response.json()["code"] == "org_visibility_change_not_permitted"
    assert response.json()["detail"]
    organization.refresh_from_db()
    assert organization.visibility == "staff-only"


@CASES
def test_owner_gets_can_change_org_true(
    organization_owner_client: Client, organization: Organization, event: Event, case: Case
) -> None:
    response = case(organization_owner_client, organization, event, False)

    assert response.status_code == 409, response.content
    assert response.json()["can_change_org"] is True
    organization.refresh_from_db()
    assert organization.visibility == "staff-only"


@CASES
def test_owner_sending_org_visibility_raises_the_org(
    organization_owner_client: Client, organization: Organization, event: Event, case: Case
) -> None:
    response = case(organization_owner_client, organization, event, True)

    assert response.status_code in {200, 201}, response.content
    organization.refresh_from_db()
    assert organization.visibility == "unlisted"
