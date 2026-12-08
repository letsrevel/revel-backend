"""ETag / If-Match on the event admin routes (#1777)."""

import typing as t

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from common.concurrency import etag_for
from events.models import Event, OrganizationStaff

pytestmark = pytest.mark.django_db


def _put(client: Client, event: Event, payload: dict[str, object], if_match: str | None = None) -> t.Any:
    url = reverse("api:edit_event", kwargs={"event_id": event.pk})
    headers = None if if_match is None else {"If-Match": if_match}
    return client.put(url, data=orjson.dumps(payload), content_type="application/json", headers=headers)


def _get_etag(client: Client, event: Event) -> str:
    response = client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk}))
    assert response.status_code == 200
    return str(response["ETag"])


def test_get_returns_strong_etag(organization_owner_client: Client, event: Event) -> None:
    etag = _get_etag(organization_owner_client, event)
    assert etag.startswith('"') and etag.endswith('"')
    assert not etag.startswith("W/")


def test_put_with_matching_tag_succeeds_and_returns_new_tag(organization_owner_client: Client, event: Event) -> None:
    etag = _get_etag(organization_owner_client, event)
    response = _put(organization_owner_client, event, {"name": "Renamed"}, if_match=etag)
    assert response.status_code == 200
    assert response["ETag"] != etag
    event.refresh_from_db()
    assert response["ETag"] == etag_for(event)
    assert event.name == "Renamed"


def test_put_with_stale_tag_is_412_and_writes_nothing(organization_owner_client: Client, event: Event) -> None:
    etag = _get_etag(organization_owner_client, event)
    assert _put(organization_owner_client, event, {"name": "First"}, if_match=etag).status_code == 200
    response = _put(organization_owner_client, event, {"name": "Second"}, if_match=etag)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    assert response.json()["detail"]
    event.refresh_from_db()
    assert event.name == "First"


def test_put_without_header_is_not_checked(organization_owner_client: Client, event: Event) -> None:
    assert _put(organization_owner_client, event, {"name": "A"}).status_code == 200
    assert _put(organization_owner_client, event, {"name": "B"}).status_code == 200


def test_put_with_weak_form_of_current_tag_succeeds(organization_owner_client: Client, event: Event) -> None:
    etag = _get_etag(organization_owner_client, event)
    assert _put(organization_owner_client, event, {"name": "Weak"}, if_match=f"W/{etag}").status_code == 200


def test_put_with_star_succeeds(organization_owner_client: Client, event: Event) -> None:
    assert _put(organization_owner_client, event, {"name": "Star"}, if_match="*").status_code == 200


def test_slug_patch_returns_etag_and_old_tag_is_stale(organization_owner_client: Client, event: Event) -> None:
    old = _get_etag(organization_owner_client, event)
    url = reverse("api:edit_event_slug", kwargs={"event_id": event.pk})
    response = organization_owner_client.patch(
        url, data=orjson.dumps({"slug": "new-slug"}), content_type="application/json"
    )
    assert response.status_code == 200
    new = response["ETag"]
    assert new != old
    assert _put(organization_owner_client, event, {"name": "X"}, if_match=old).status_code == 412
    assert _put(organization_owner_client, event, {"name": "X"}, if_match=new).status_code == 200


def test_waitlist_save_bumps_tag(organization_owner_client: Client, event: Event) -> None:
    old = _get_etag(organization_owner_client, event)
    event.waitlist_open = not event.waitlist_open
    event.save(update_fields=["waitlist_open"])
    assert _get_etag(organization_owner_client, event) != old


def test_attendee_count_save_keeps_tag(organization_owner_client: Client, event: Event) -> None:
    old = _get_etag(organization_owner_client, event)
    event.attendee_count = 3
    event.save(update_fields=["attendee_count"])
    assert _get_etag(organization_owner_client, event) == old


def test_openapi_declares_if_match_header() -> None:
    from api.api import api

    schema = api.get_openapi_schema()
    operation = next(
        op
        for path, ops in schema["paths"].items()
        if path.endswith("/event-admin/{event_id}")
        for method, op in ops.items()
        if method == "put"
    )
    header = next(p for p in operation["parameters"] if p["in"] == "header")
    assert header["name"] == "If-Match"
    assert 412 in operation["responses"]


def test_user_without_edit_permission_gets_403_not_412(
    organization_staff_client: Client, event: Event, staff_member: OrganizationStaff
) -> None:
    perms = staff_member.permissions
    perms["default"]["edit_event"] = False
    staff_member.permissions = perms
    staff_member.save()
    response = _put(organization_staff_client, event, {"name": "Nope"}, if_match='"stale"')
    assert response.status_code == 403
