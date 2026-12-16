"""ETag / If-Match on the event admin routes (#1777)."""

import datetime
import json
import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from common.concurrency import etag_for
from events.models import Event, OrganizationStaff

pytestmark = pytest.mark.django_db


def _put(client: Client, event: Event, payload: dict[str, object], if_match: str | None = None) -> t.Any:
    url = reverse("api:edit_event", kwargs={"event_id": event.pk})
    headers = None if if_match is None else {"If-Match": if_match}
    return client.put(url, data=json.dumps(payload), content_type="application/json", headers=headers)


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
        url, data=json.dumps({"slug": "new-slug"}), content_type="application/json"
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


# --- Every route that changes or returns the event sends the new ETag (self-review of #1777) ---


@pytest.mark.parametrize("url_name", ["event_delete_logo", "event_delete_cover_art"])
def test_image_delete_sends_new_etag_that_a_put_accepts(
    organization_owner_client: Client, event: Event, url_name: str, settings: t.Any, tmp_path: t.Any
) -> None:
    from django.core.files.base import ContentFile

    settings.MEDIA_ROOT = str(tmp_path)  # the file delete runs on commit, which a test never reaches

    field = "logo" if url_name == "event_delete_logo" else "cover_art"
    getattr(event, field).save("x.png", ContentFile(b"not-read"), save=False)
    Event.objects.filter(pk=event.pk).update(**{field: getattr(event, field).name})
    old = _get_etag(organization_owner_client, event)
    response = organization_owner_client.delete(reverse(f"api:{url_name}", kwargs={"event_id": event.pk}))
    assert response.status_code == 204
    new = response["ETag"]
    assert new != old
    assert new == _get_etag(organization_owner_client, event)
    assert _put(organization_owner_client, event, {"name": "After delete"}, if_match=new).status_code == 200


def test_waitlist_settings_patch_sends_new_etag(organization_owner_client: Client, event: Event) -> None:
    old = _get_etag(organization_owner_client, event)
    url = reverse("api:update_waitlist_settings", kwargs={"event_id": event.pk})
    response = organization_owner_client.patch(
        url, data=json.dumps({"waitlist_open": True}), content_type="application/json"
    )
    assert response.status_code == 200
    new = response["ETag"]
    assert new != old
    assert _put(organization_owner_client, event, {"name": "After waitlist"}, if_match=new).status_code == 200
    get = organization_owner_client.get(reverse("api:get_waitlist_settings", kwargs={"event_id": event.pk}))
    assert get["ETag"] == _get_etag(organization_owner_client, event)


def test_duplicate_sends_etag_of_the_copy(organization_owner_client: Client, event: Event) -> None:
    from datetime import timedelta

    url = reverse("api:duplicate_event", kwargs={"event_id": event.pk})
    payload = {"name": "Copy", "start": (event.start + timedelta(days=7)).isoformat()}
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200
    copy = Event.objects.get(pk=response.json()["id"])
    assert response["ETag"] == etag_for(copy)


def test_create_event_sends_etag(organization_owner_client: Client, event: Event) -> None:
    from datetime import timedelta

    url = reverse("api:create_event", kwargs={"slug": event.organization.slug})
    payload = {
        "name": "Fresh",
        "start": (event.start + timedelta(days=3)).isoformat(),
        "visibility": "public",
        "event_type": "public",
    }
    response = organization_owner_client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200, response.content
    created = Event.objects.get(pk=response.json()["id"])
    assert response["ETag"] == etag_for(created)


def test_cors_preflight_allows_if_match_and_exposes_etag(
    organization_owner_client: Client, event: Event, settings: t.Any
) -> None:
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = ["https://frontend.example"]
    url = reverse("api:edit_event", kwargs={"event_id": event.pk})
    preflight = Client().options(
        url,
        headers={
            "Origin": "https://frontend.example",
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "if-match, content-type",
        },
    )
    assert "if-match" in preflight["Access-Control-Allow-Headers"].lower()
    get = organization_owner_client.get(
        reverse("api:get_event_admin", kwargs={"event_id": event.pk}), headers={"Origin": "https://frontend.example"}
    )
    assert "etag" in get["Access-Control-Expose-Headers"].lower()


@pytest.mark.parametrize("route", ["slug", "schedule", "waitlist"])
def test_partial_write_returns_the_row_it_tags(
    organization_owner_client: Client, event: Event, route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another editor's change between the load and the save is in the body, so the tag cannot vouch for stale data."""
    from events.service import event_service

    if route == "waitlist":
        # The waitlist route saves in the controller: change the row while it loads the event.
        from events.controllers.event_admin.base import EventAdminBaseController

        original_get_one = EventAdminBaseController.get_one

        def get_one_then_concurrent_edit(self: EventAdminBaseController, event_id: t.Any) -> Event:
            loaded = original_get_one(self, event_id)
            Event.objects.filter(pk=event_id).update(waitlist_lottery_mode=not loaded.waitlist_lottery_mode)
            return loaded

        monkeypatch.setattr(EventAdminBaseController, "get_one", get_one_then_concurrent_edit)
        url = reverse("api:update_waitlist_settings", kwargs={"event_id": event.pk})
        response = organization_owner_client.patch(
            url, data=json.dumps({"waitlist_open": True}), content_type="application/json"
        )
        assert response.status_code == 200, response.content
        event.refresh_from_db()
        assert response.json()["waitlist_lottery_mode"] == event.waitlist_lottery_mode  # the other editor's write
        assert response["ETag"] == etag_for(event)
        return

    name = "update_slug" if route == "slug" else "update_event_schedule"
    original = getattr(event_service, name)

    def concurrent_edit_then_save(target: Event, *args: t.Any, **kwargs: t.Any) -> Event:
        Event.objects.filter(pk=target.pk).update(name="Changed by another editor")
        return t.cast(Event, original(target, *args, **kwargs))

    monkeypatch.setattr(event_service, name, concurrent_edit_then_save)
    if route == "slug":
        url = reverse("api:edit_event_slug", kwargs={"event_id": event.pk})
        response = organization_owner_client.patch(
            url, data=json.dumps({"slug": "fresh-slug"}), content_type="application/json"
        )
    else:
        url = reverse("api:update_event_schedule", kwargs={"event_id": event.pk})
        response = organization_owner_client.put(
            url, data=json.dumps({"sessions": []}), content_type="application/json"
        )
    assert response.status_code == 200, response.content
    assert response.json()["name"] == "Changed by another editor"
    event.refresh_from_db()
    assert response["ETag"] == etag_for(event)


# --- If-Match on the slug route and the four image routes (#1857) ---

_IMAGE_ROUTES = [
    ("event_upload_logo", "logo", "post"),
    ("event_upload_cover_art", "cover_art", "post"),
    ("event_delete_logo", "logo", "delete"),
    ("event_delete_cover_art", "cover_art", "delete"),
]


def _patch_slug(client: Client, event: Event, slug: str, if_match: str | None = None) -> t.Any:
    url = reverse("api:edit_event_slug", kwargs={"event_id": event.pk})
    headers = None if if_match is None else {"If-Match": if_match}
    return client.patch(url, data=json.dumps({"slug": slug}), content_type="application/json", headers=headers)


def test_slug_patch_with_stale_tag_is_412_and_slug_unchanged(organization_owner_client: Client, event: Event) -> None:
    old_slug = event.slug
    stale = _get_etag(organization_owner_client, event)
    assert _put(organization_owner_client, event, {"name": "Moved on"}).status_code == 200
    response = _patch_slug(organization_owner_client, event, "stale-slug", if_match=stale)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    event.refresh_from_db()
    assert event.slug == old_slug


def test_slug_patch_with_matching_tag_works_and_tag_moves(organization_owner_client: Client, event: Event) -> None:
    etag = _get_etag(organization_owner_client, event)
    response = _patch_slug(organization_owner_client, event, "matching-slug", if_match=etag)
    assert response.status_code == 200
    assert response["ETag"] != etag
    event.refresh_from_db()
    assert event.slug == "matching-slug"
    assert response["ETag"] == etag_for(event)


def test_slug_patch_without_header_is_not_checked(organization_owner_client: Client, event: Event) -> None:
    assert _patch_slug(organization_owner_client, event, "no-header-slug").status_code == 200


def _png() -> t.Any:
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")
    return SimpleUploadedFile("pic.png", buf.getvalue(), content_type="image/png")


def _call_image_route(
    client: Client, event: Event, url_name: str, field: str, verb: str, if_match: str | None
) -> t.Any:
    url = reverse(f"api:{url_name}", kwargs={"event_id": event.pk})
    headers = None if if_match is None else {"If-Match": if_match}
    if verb == "post":
        return client.post(url, data={field: _png()}, headers=headers)
    return client.delete(url, headers=headers)


def _give_image(event: Event, field: str) -> str:
    from django.core.files.base import ContentFile

    getattr(event, field).save("x.png", ContentFile(b"not-read"), save=False)
    Event.objects.filter(pk=event.pk).update(**{field: getattr(event, field).name})
    return str(getattr(event, field).name)


@pytest.fixture(autouse=True)
def _media_root(settings: t.Any, tmp_path: t.Any) -> None:
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.mark.parametrize(("url_name", "field", "verb"), _IMAGE_ROUTES)
def test_image_route_with_stale_tag_is_412_and_image_unchanged(
    organization_owner_client: Client, event: Event, url_name: str, field: str, verb: str
) -> None:
    before = _give_image(event, field)
    stale = _get_etag(organization_owner_client, event)
    assert _put(organization_owner_client, event, {"name": "Moved on"}).status_code == 200
    response = _call_image_route(organization_owner_client, event, url_name, field, verb, stale)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    event.refresh_from_db()
    assert getattr(event, field).name == before


@pytest.mark.parametrize(("url_name", "field", "verb"), _IMAGE_ROUTES)
def test_image_route_with_matching_tag_works_and_tag_moves(
    organization_owner_client: Client, event: Event, url_name: str, field: str, verb: str
) -> None:
    before = _give_image(event, field)
    etag = _get_etag(organization_owner_client, event)
    response = _call_image_route(organization_owner_client, event, url_name, field, verb, etag)
    assert response.status_code in (200, 204)
    assert response["ETag"] != etag
    event.refresh_from_db()
    assert response["ETag"] == etag_for(event)
    assert getattr(event, field).name != before if verb == "post" else not getattr(event, field)


@pytest.mark.parametrize(("url_name", "field", "verb"), _IMAGE_ROUTES)
def test_image_route_without_header_is_not_checked(
    organization_owner_client: Client, event: Event, url_name: str, field: str, verb: str
) -> None:
    _give_image(event, field)
    response = _call_image_route(organization_owner_client, event, url_name, field, verb, None)
    assert response.status_code in (200, 204)


@pytest.mark.parametrize(
    "url_name",
    ["edit_event_slug", "event_upload_logo", "event_upload_cover_art", "event_delete_logo", "event_delete_cover_art"],
)
def test_openapi_declares_if_match_and_412_on_slug_and_image_routes(url_name: str) -> None:
    from api.api import api

    schema = api.get_openapi_schema()
    path = reverse(f"api:{url_name}", kwargs={"event_id": "00000000-0000-0000-0000-000000000000"}).replace(
        "00000000-0000-0000-0000-000000000000", "{event_id}"
    )
    # the schema paths have no "/api" prefix when the api is mounted there
    ops = next(v for k, v in schema["paths"].items() if path.endswith(k))
    op = next(iter(ops.values()))
    assert any(p["name"] == "If-Match" and p["in"] == "header" for p in op["parameters"])
    assert 412 in op["responses"]


def _editor_payload(client: Client, event: Event) -> dict[str, t.Any]:
    """The editor sends back what the admin GET returned, narrowed to the edit schema."""
    body = client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk})).json()
    from events.schema import EventEditSchema

    return {k: v for k, v in body.items() if k in EventEditSchema.model_fields and v is not None}


@pytest.mark.parametrize("variant", ["rename", "noop", "occurrence", "capacity_and_dates"])
def test_editor_save_chain_event_schedule_faq_has_no_false_412(
    organization_owner_client: Client, event: Event, variant: str, django_capture_on_commit_callbacks: t.Any
) -> None:
    """#1921: the ETag the event PUT returns must be the tag of the row it wrote, so the next PUT is accepted."""
    if variant == "occurrence":
        event.occurrence_index = 1
        event.save(update_fields=["occurrence_index"])
    etag = _get_etag(organization_owner_client, event)
    payload = _editor_payload(organization_owner_client, event)
    if variant in ("rename", "occurrence"):
        payload["name"] = "Renamed by editor"
    if variant == "capacity_and_dates":
        payload["max_attendees"] = 500
        payload["start"] = (event.start + datetime.timedelta(hours=1)).isoformat()
        payload["end"] = (event.end + datetime.timedelta(hours=1)).isoformat()
    with django_capture_on_commit_callbacks(execute=True):
        response = _put(organization_owner_client, event, payload, if_match=etag)
    assert response.status_code == 200
    event.refresh_from_db()
    assert response["ETag"] == etag_for(event)

    schedule = organization_owner_client.put(
        reverse("api:update_event_schedule", kwargs={"event_id": event.pk}),
        data=json.dumps({"sessions": []}),
        content_type="application/json",
        headers={"If-Match": response["ETag"]},
    )
    assert schedule.status_code == 200, schedule.content
    faq = organization_owner_client.put(
        reverse("api:update_event_faq", kwargs={"event_id": event.pk}),
        data=json.dumps({"entries": []}),
        content_type="application/json",
        headers={"If-Match": schedule["ETag"]},
    )
    assert faq.status_code == 200, faq.content
