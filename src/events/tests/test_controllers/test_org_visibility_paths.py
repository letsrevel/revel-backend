"""Event paths that make an event need a more visible organization (#1882).

Status change, create and edit take the org lock, answer 409 ``org_visibility_too_low`` when the org is
too low, and raise the org in the same transaction when the request carries an allowed ``org_visibility``.
"""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from events.models import Event, Organization

pytestmark = pytest.mark.django_db

Visibility = Organization.Visibility


def _set_org(organization: Organization, visibility: str) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=visibility)


def _org_visibility(organization: Organization) -> str:
    organization.refresh_from_db()
    return str(organization.visibility)


def _prepare(event: Event, *, status: str = "draft", visibility: str = "public", future: bool = True) -> Event:
    """Put the fixture event into a known state; a future event is not ended, a past one is."""
    now = timezone.now()
    start, end = (
        (now + timedelta(days=1), now + timedelta(days=2))
        if future
        else (now - timedelta(days=2), now - timedelta(days=1))
    )
    Event.objects.filter(pk=event.pk).update(status=status, visibility=visibility, start=start, end=end)
    event.refresh_from_db()
    return event


def _post_status(client: Client, event: Event, status: str, body: dict[str, t.Any] | None = None) -> t.Any:
    url = reverse("api:update_event_status", kwargs={"event_id": event.pk, "status": status})
    return client.post(url, data=json.dumps(body or {}), content_type="application/json")


# --- a. update-status ---


def test_open_in_staff_only_org_is_409_with_the_full_body(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """The 409 names the minimum, the current value and the values a retry may send."""
    _set_org(organization, "staff-only")
    _prepare(event)

    response = _post_status(organization_owner_client, event, "open")

    assert response.status_code == 409
    body = response.json()
    assert set(body) == {"code", "detail", "required_min", "current", "allowed", "can_change_org"}
    assert body["code"] == "org_visibility_too_low"
    assert body["required_min"] == "unlisted"
    assert body["current"] == "staff-only"
    assert body["allowed"] == ["public", "unlisted"]
    assert body["can_change_org"] is True
    assert body["detail"]
    event.refresh_from_db()
    assert event.status == Event.EventStatus.DRAFT
    assert _org_visibility(organization) == "staff-only"


def test_retry_with_org_visibility_opens_the_event_and_raises_the_org(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event)

    response = _post_status(organization_owner_client, event, "open", {"org_visibility": "unlisted"})

    assert response.status_code == 200, response.content
    event.refresh_from_db()
    assert event.status == Event.EventStatus.OPEN
    assert _org_visibility(organization) == "unlisted"


def test_live_to_live_status_change_in_a_rule_breaking_org_is_allowed(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """open -> closed -> open widens nothing, so it never fails, even in an org that breaks the rule today."""
    _set_org(organization, "staff-only")
    _prepare(event, status="open")

    closed = _post_status(organization_owner_client, event, "closed")
    assert closed.status_code == 200, closed.content
    event.refresh_from_db()
    assert event.status == Event.EventStatus.CLOSED

    reopened = _post_status(organization_owner_client, event, "open")
    assert reopened.status_code == 200, reopened.content
    event.refresh_from_db()
    assert event.status == Event.EventStatus.OPEN
    assert _org_visibility(organization) == "staff-only"


def test_members_only_event_allows_members_only_org(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event, visibility="members-only")

    refused = _post_status(organization_owner_client, event, "open")
    assert refused.status_code == 409
    assert refused.json()["required_min"] == "members-only"
    assert refused.json()["allowed"] == ["public", "unlisted", "members-only"]

    response = _post_status(organization_owner_client, event, "open", {"org_visibility": "members-only"})

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "members-only"


def test_members_only_target_is_not_allowed_for_a_public_event(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event, visibility="public")

    response = _post_status(organization_owner_client, event, "open", {"org_visibility": "members-only"})

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    event.refresh_from_db()
    assert event.status == Event.EventStatus.DRAFT
    assert _org_visibility(organization) == "staff-only"


def test_org_visible_enough_needs_no_field_and_is_left_alone(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "unlisted")
    _prepare(event)

    response = _post_status(organization_owner_client, event, "open")

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "unlisted"


def test_org_visibility_is_ignored_when_the_org_is_already_visible_enough(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """The field never lowers or changes an org that already meets the need."""
    _set_org(organization, "public")
    _prepare(event)

    response = _post_status(organization_owner_client, event, "open", {"org_visibility": "unlisted"})

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "public"


@pytest.mark.parametrize("value", ["private", "staff-only"])
def test_org_visibility_target_rejects_private_and_staff_only(
    organization_owner_client: Client, organization: Organization, event: Event, value: str
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event)

    response = _post_status(organization_owner_client, event, "open", {"org_visibility": value})

    assert response.status_code == 422
    event.refresh_from_db()
    assert event.status == Event.EventStatus.DRAFT


@pytest.mark.parametrize("target", ["cancelled", "draft"])
def test_status_change_that_is_not_live_never_409s(
    organization_owner_client: Client, organization: Organization, event: Event, target: str
) -> None:
    """The org already breaks the rule (staff-only, live public event); leaving live state needs nothing."""
    _set_org(organization, "staff-only")
    _prepare(event, status="open")

    response = _post_status(organization_owner_client, event, target)

    assert response.status_code == 200, response.content
    event.refresh_from_db()
    assert event.status == target


# --- b. create-event ---


def _create_payload(**overrides: t.Any) -> dict[str, t.Any]:
    start = timezone.now() + timedelta(days=3)
    payload: dict[str, t.Any] = {
        "name": "Created event",
        "start": start.isoformat(),
        "end": (start + timedelta(hours=2)).isoformat(),
        "event_type": "public",
        "visibility": "public",
    }
    payload.update(overrides)
    return payload


def _create(client: Client, organization: Organization, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:create_event", kwargs={"slug": organization.slug})
    return client.post(url, data=json.dumps(payload), content_type="application/json")


def test_create_open_event_in_staff_only_org_is_409_and_creates_nothing(
    organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")
    before = Event.objects.filter(organization=organization).count()

    response = _create(organization_owner_client, organization, _create_payload(status="open"))

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    assert response.json()["required_min"] == "unlisted"
    assert Event.objects.filter(organization=organization).count() == before
    assert _org_visibility(organization) == "staff-only"


def test_create_open_event_with_org_visibility_raises_the_org(
    organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")

    response = _create(organization_owner_client, organization, _create_payload(status="open", org_visibility="public"))

    assert response.status_code == 200, response.content
    assert Event.objects.get(pk=response.json()["id"]).status == Event.EventStatus.OPEN
    assert _org_visibility(organization) == "public"


def test_create_draft_event_in_staff_only_org_needs_no_check(
    organization_owner_client: Client, organization: Organization
) -> None:
    _set_org(organization, "staff-only")

    response = _create(organization_owner_client, organization, _create_payload())

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "staff-only"


# --- c. edit event ---


def _edit(client: Client, event: Event, payload: dict[str, t.Any]) -> t.Any:
    url = reverse("api:edit_event", kwargs={"event_id": event.pk})
    return client.put(url, data=json.dumps(payload), content_type="application/json")


def test_widening_a_live_event_in_a_staff_only_org_is_409(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="staff-only")

    response = _edit(organization_owner_client, event, {"visibility": "public"})

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    event.refresh_from_db()
    assert event.visibility == "staff-only"
    assert _org_visibility(organization) == "staff-only"


def test_widening_with_org_visibility_raises_the_org(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="staff-only")

    response = _edit(organization_owner_client, event, {"visibility": "public", "org_visibility": "unlisted"})

    assert response.status_code == 200, response.content
    event.refresh_from_db()
    assert event.visibility == "public"
    assert _org_visibility(organization) == "unlisted"


def test_editing_the_name_of_a_live_event_in_a_rule_breaking_org_is_allowed(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """The requirement does not increase, so there is no check, even if the org breaks the rule today."""
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="public")

    response = _edit(organization_owner_client, event, {"name": "Renamed"})

    assert response.status_code == 200, response.content
    event.refresh_from_db()
    assert event.name == "Renamed"
    assert _org_visibility(organization) == "staff-only"


def test_resending_the_same_visibility_of_a_live_event_is_allowed(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """``visibility`` in the body locks the org, but the requirement is unchanged."""
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="public")

    response = _edit(organization_owner_client, event, {"visibility": "public", "name": "Same"})

    assert response.status_code == 200, response.content


def test_rescheduling_an_ended_live_event_into_the_future_is_409(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    """A past event needs nothing, so moving it into the future raises the requirement."""
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="public", future=False)
    start = timezone.now() + timedelta(days=5)

    response = _edit(
        organization_owner_client,
        event,
        {"start": start.isoformat(), "end": (start + timedelta(hours=2)).isoformat()},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "org_visibility_too_low"
    event.refresh_from_db()
    assert event.end < timezone.now()
    assert _org_visibility(organization) == "staff-only"


def test_rescheduling_an_ended_live_event_with_org_visibility_works(
    organization_owner_client: Client, organization: Organization, event: Event
) -> None:
    _set_org(organization, "staff-only")
    _prepare(event, status="open", visibility="public", future=False)
    start = timezone.now() + timedelta(days=5)

    response = _edit(
        organization_owner_client,
        event,
        {"start": start.isoformat(), "end": (start + timedelta(hours=2)).isoformat(), "org_visibility": "unlisted"},
    )

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "unlisted"
