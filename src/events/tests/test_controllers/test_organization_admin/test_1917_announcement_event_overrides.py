"""An announcement to one event's attendees follows that event's staff override (#1917).

The announcement routes are gated by the default map. A route whose announcement targets one event also
needs ``send_announcements`` for that event, so an override that revokes it there refuses the request.
"""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Announcement, Event, Organization, OrganizationStaff, PermissionMap, PermissionsSchema

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory(username="ann_owner", email_verified=True)


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Ann Org", slug="ann-org", owner=owner)


def _event(org: Organization, slug: str) -> Event:
    return Event.objects.create(
        organization=org,
        name=slug,
        slug=slug,
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        start=timezone.now() + timedelta(days=7),
    )


@pytest.fixture
def denied_event(org: Organization) -> Event:
    return _event(org, "denied-event")


@pytest.fixture
def allowed_event(org: Organization) -> Event:
    return _event(org, "allowed-event")


def _client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def staff(org: Organization, revel_user_factory: RevelUserFactory, denied_event: Event) -> RevelUser:
    """Default ``send_announcements`` on; the override for ``denied_event`` revokes it."""
    user = revel_user_factory(username="ann_staff")
    schema = PermissionsSchema(
        default=PermissionMap(send_announcements=True),
        event_overrides={denied_event.id: {"send_announcements": False}},
    )
    OrganizationStaff.objects.create(organization=org, user=user, permissions=schema.model_dump(mode="json"))
    return user


def _create(client: Client, org: Organization, **target: t.Any) -> int:
    payload = {"title": "Hello", "body": "Body", "past_visibility": True, **target}
    url = reverse("api:create_announcement", kwargs={"slug": org.slug})
    return int(client.post(url, data=json.dumps(payload), content_type="application/json").status_code)


def _draft(org: Organization, owner: RevelUser, event: Event) -> Announcement:
    return Announcement.objects.create(
        organization=org,
        title="Draft",
        body="Body",
        event=event,
        created_by=owner,
        status=Announcement.AnnouncementStatus.DRAFT,
    )


def _url(name: str, org: Organization, announcement: Announcement) -> str:
    return reverse(f"api:{name}", kwargs={"slug": org.slug, "announcement_id": announcement.id})


def _put(client: Client, org: Organization, announcement: Announcement, payload: dict[str, t.Any]) -> int:
    url = _url("update_announcement", org, announcement)
    return int(client.put(url, data=json.dumps(payload), content_type="application/json").status_code)


def test_create_on_an_event_follows_the_override(
    org: Organization, staff: RevelUser, denied_event: Event, allowed_event: Event
) -> None:
    client = _client(staff)
    assert _create(client, org, event_id=str(allowed_event.id)) == 201
    assert _create(client, org, target_all_members=True) == 201
    assert _create(client, org, event_id=str(denied_event.id)) == 403
    assert not Announcement.objects.filter(event=denied_event).exists()


def test_override_on_keeps_the_event_allowed(
    org: Organization, revel_user_factory: RevelUserFactory, allowed_event: Event
) -> None:
    user = revel_user_factory(username="ann_staff_on")
    schema = PermissionsSchema(
        default=PermissionMap(send_announcements=True),
        event_overrides={allowed_event.id: {"send_announcements": True}},
    )
    OrganizationStaff.objects.create(organization=org, user=user, permissions=schema.model_dump(mode="json"))
    assert _create(_client(user), org, event_id=str(allowed_event.id)) == 201


def test_an_override_that_leaves_the_right_out_keeps_the_event_allowed(
    org: Organization, revel_user_factory: RevelUserFactory, allowed_event: Event
) -> None:
    user = revel_user_factory(username="ann_staff_left_out")
    schema = PermissionsSchema(
        default=PermissionMap(send_announcements=True),
        event_overrides={allowed_event.id: {"check_in_attendees": True}},
    )
    OrganizationStaff.objects.create(organization=org, user=user, permissions=schema.model_dump(mode="json"))
    assert _create(_client(user), org, event_id=str(allowed_event.id)) == 201


def test_owner_is_not_affected(org: Organization, owner: RevelUser, staff: RevelUser, denied_event: Event) -> None:
    assert _create(_client(owner), org, event_id=str(denied_event.id)) == 201


def test_retarget_to_a_denied_event_is_refused(
    org: Organization, owner: RevelUser, staff: RevelUser, denied_event: Event, allowed_event: Event
) -> None:
    client = _client(staff)
    announcement = _draft(org, owner, allowed_event)
    assert _put(client, org, announcement, {"title": "Renamed"}) == 200
    assert _put(client, org, announcement, {"event_id": str(denied_event.id)}) == 403
    announcement.refresh_from_db()
    assert announcement.event_id == allowed_event.id


def test_edit_send_and_schedule_of_a_denied_event_are_refused(
    org: Organization, owner: RevelUser, staff: RevelUser, denied_event: Event, allowed_event: Event
) -> None:
    client = _client(staff)
    allowed = _draft(org, owner, allowed_event)
    denied = _draft(org, owner, denied_event)
    schedule = {"scheduled_at": (timezone.now() + timedelta(days=1)).isoformat()}

    assert _put(client, org, denied, {"title": "Renamed"}) == 403
    assert client.post(_url("send_announcement", org, denied), content_type="application/json").status_code == 403
    response = client.post(
        _url("schedule_announcement", org, denied), data=json.dumps(schedule), content_type="application/json"
    )
    assert response.status_code == 403
    denied.refresh_from_db()
    assert denied.status == Announcement.AnnouncementStatus.DRAFT
    assert denied.title == "Draft"

    response = client.post(
        _url("schedule_announcement", org, allowed), data=json.dumps(schedule), content_type="application/json"
    )
    assert response.status_code == 200
    other = _draft(org, owner, allowed_event)
    assert client.post(_url("send_announcement", org, other), content_type="application/json").status_code == 200


def test_unschedule_and_delete_of_a_denied_event_are_refused(
    org: Organization, owner: RevelUser, staff: RevelUser, denied_event: Event, allowed_event: Event
) -> None:
    client = _client(staff)
    scheduled = {
        "status": Announcement.AnnouncementStatus.SCHEDULED,
        "scheduled_at": timezone.now() + timedelta(days=1),
    }
    denied = _draft(org, owner, denied_event)
    Announcement.objects.filter(pk=denied.pk).update(**scheduled)
    allowed = _draft(org, owner, allowed_event)
    Announcement.objects.filter(pk=allowed.pk).update(**scheduled)

    assert client.post(_url("unschedule_announcement", org, denied), content_type="application/json").status_code == 403
    assert client.delete(_url("delete_announcement", org, denied)).status_code == 403
    denied.refresh_from_db()
    assert denied.status == Announcement.AnnouncementStatus.SCHEDULED

    assert (
        client.post(_url("unschedule_announcement", org, allowed), content_type="application/json").status_code == 200
    )
    assert client.delete(_url("delete_announcement", org, allowed)).status_code == 204
