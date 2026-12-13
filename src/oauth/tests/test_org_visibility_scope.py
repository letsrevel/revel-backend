"""An app token needs the org-edit scope to raise the org visibility (#1882).

The owner holds ``edit_organization`` as a person. An app token without ``org:settings`` is refused the
org change all the same: ``can_change_org`` is false and ``org_visibility`` gets a 403.
"""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization
from oauth.models import OAuthApplication
from oauth.tests.test_auth_class import make_access_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def draft_event(organization: Organization) -> Event:
    """A draft public future event in a staff-only org."""
    Organization.objects.filter(pk=organization.pk).update(visibility="staff-only")
    now = timezone.now()
    return Event.objects.create(
        organization=organization,
        name="Draft",
        slug="draft",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.DRAFT,
        start=now + timedelta(days=1),
        end=now + timedelta(days=2),
    )


def _publish(
    owner: RevelUser, app: OAuthApplication, scopes: str, event: Event, body: dict[str, t.Any] | None = None
) -> t.Any:
    client = Client(HTTP_AUTHORIZATION=f"Bearer {make_access_token(owner, app, scopes)}")
    url = reverse("api:update_event_status", kwargs={"event_id": event.pk, "status": "open"})
    return client.post(url, data=json.dumps(body or {}), content_type="application/json")


def test_token_without_org_edit_scope_gets_409_with_can_change_org_false(
    organization: Organization, oauth_app: OAuthApplication, draft_event: Event
) -> None:
    response = _publish(organization.owner, oauth_app, "org:read org:events", draft_event)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "org_visibility_too_low"
    assert response.json()["can_change_org"] is False


def test_token_without_org_edit_scope_sending_org_visibility_gets_403(
    organization: Organization, oauth_app: OAuthApplication, draft_event: Event
) -> None:
    response = _publish(
        organization.owner, oauth_app, "org:read org:events", draft_event, {"org_visibility": "unlisted"}
    )

    assert response.status_code == 403, response.content
    assert response.json()["code"] == "org_visibility_change_not_permitted"
    organization.refresh_from_db()
    draft_event.refresh_from_db()
    assert organization.visibility == "staff-only"
    assert draft_event.status == Event.EventStatus.DRAFT


def test_token_with_org_edit_scope_raises_the_org(
    organization: Organization, oauth_app: OAuthApplication, draft_event: Event
) -> None:
    response = _publish(
        organization.owner, oauth_app, "org:read org:events org:settings", draft_event, {"org_visibility": "unlisted"}
    )

    assert response.status_code == 200, response.content
    organization.refresh_from_db()
    draft_event.refresh_from_db()
    assert organization.visibility == "unlisted"
    assert draft_event.status == Event.EventStatus.OPEN
