"""Tests for the event FAQ list endpoint (#1801) and If-Match on the schedule endpoint."""

import typing as t

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from common.concurrency import etag_for
from events.models import Event, OrganizationStaff

pytestmark = pytest.mark.django_db


def _url(event: Event) -> str:
    return reverse("api:update_event_faq", kwargs={"event_id": event.pk})


def _put(client: Client, event: Event, entries: list[dict[str, str]], if_match: str | None = None) -> t.Any:
    headers = None if if_match is None else {"If-Match": if_match}
    return client.put(
        _url(event), data=orjson.dumps({"entries": entries}), content_type="application/json", headers=headers
    )


def _entry(i: int = 1) -> dict[str, str]:
    return {"question": f"Question {i}?", "answer": f"Answer {i}"}


def test_owner_replaces_list_in_order(organization_owner_client: Client, event: Event) -> None:
    response = _put(organization_owner_client, event, [_entry(2), _entry(1), _entry(3)])
    assert response.status_code == 200, response.content
    assert [e["question"] for e in response.json()["faq"]] == ["Question 2?", "Question 1?", "Question 3?"]
    event.refresh_from_db()
    assert [e["answer"] for e in event.faq] == ["Answer 2", "Answer 1", "Answer 3"]


def test_second_put_replaces_and_empty_clears(organization_owner_client: Client, event: Event) -> None:
    assert _put(organization_owner_client, event, [_entry(1), _entry(2), _entry(3)]).status_code == 200
    assert _put(organization_owner_client, event, [_entry(9)]).status_code == 200
    event.refresh_from_db()
    assert [e["question"] for e in event.faq] == ["Question 9?"]
    assert _put(organization_owner_client, event, []).status_code == 200
    event.refresh_from_db()
    assert event.faq == []


def test_answer_is_sanitized(organization_owner_client: Client, event: Event) -> None:
    entry = {"question": "Q?", "answer": "<script>alert(1)</script>**bold**"}
    assert _put(organization_owner_client, event, [entry]).status_code == 200
    event.refresh_from_db()
    assert "<script>" not in event.faq[0]["answer"]
    assert "**bold**" in event.faq[0]["answer"]


@pytest.mark.parametrize(
    "entries",
    [
        [{"question": "", "answer": "A"}],
        [{"question": "q" * 201, "answer": "A"}],
        [{"question": "Q", "answer": "a" * 2001}],
        [{"question": f"Q{i}", "answer": "A"} for i in range(51)],
    ],
    ids=["empty-question", "long-question", "long-answer", "too-many"],
)
def test_invalid_entries_rejected(
    organization_owner_client: Client, event: Event, entries: list[dict[str, str]]
) -> None:
    response = _put(organization_owner_client, event, entries)
    assert response.status_code == 422, response.content
    event.refresh_from_db()
    assert event.faq == []


def test_staff_without_edit_event_forbidden(
    organization_staff_client: Client, staff_member: OrganizationStaff, event: Event
) -> None:
    perms = staff_member.permissions
    perms["default"]["edit_event"] = False
    staff_member.permissions = perms
    staff_member.save()
    assert _put(organization_staff_client, event, [_entry()]).status_code == 403


def test_member_forbidden(member_client: Client, event: Event) -> None:
    assert _put(member_client, event, [_entry()]).status_code == 403


def test_anonymous_unauthorized(client: Client, event: Event) -> None:
    assert _put(client, event, [_entry()]).status_code == 401


def test_stale_if_match_is_412_and_writes_nothing(organization_owner_client: Client, event: Event) -> None:
    etag = str(organization_owner_client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk}))["ETag"])
    assert _put(organization_owner_client, event, [_entry(1)], if_match=etag).status_code == 200
    response = _put(organization_owner_client, event, [_entry(2)], if_match=etag)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    event.refresh_from_db()
    assert [e["question"] for e in event.faq] == ["Question 1?"]


def test_matching_if_match_succeeds_with_new_etag(organization_owner_client: Client, event: Event) -> None:
    etag = str(organization_owner_client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk}))["ETag"])
    response = _put(organization_owner_client, event, [_entry()], if_match=etag)
    assert response.status_code == 200
    event.refresh_from_db()
    assert response["ETag"] != etag
    assert response["ETag"] == etag_for(event)


def test_public_event_detail_contains_faq(organization_owner_client: Client, client: Client, event: Event) -> None:
    assert _put(organization_owner_client, event, [_entry()]).status_code == 200
    response = client.get(reverse("api:get_event", kwargs={"event_id": event.pk}))
    assert response.status_code == 200, response.content
    assert response.json()["faq"] == [_entry()]


def test_schedule_put_stale_if_match_is_412(organization_owner_client: Client, event: Event) -> None:
    url = reverse("api:update_event_schedule", kwargs={"event_id": event.pk})
    etag = str(organization_owner_client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk}))["ETag"])
    first = {"sessions": [{"title": "First", "offset_minutes": 0}]}
    ok = organization_owner_client.put(
        url, data=orjson.dumps(first), content_type="application/json", headers={"If-Match": etag}
    )
    assert ok.status_code == 200, ok.content
    second = {"sessions": [{"title": "Second", "offset_minutes": 5}]}
    response = organization_owner_client.put(
        url, data=orjson.dumps(second), content_type="application/json", headers={"If-Match": etag}
    )
    assert response.status_code == 412
    event.refresh_from_db()
    assert [s["title"] for s in event.schedule] == ["First"]


def test_body_without_entries_is_refused_and_keeps_the_faq(organization_owner_client: Client, event: Event) -> None:
    """A full-list replace must not read a forgotten field as "delete everything"."""
    assert _put(organization_owner_client, event, [_entry(1)]).status_code == 200
    url = reverse("api:update_event_faq", kwargs={"event_id": event.pk})
    response = organization_owner_client.put(url, data=orjson.dumps({}), content_type="application/json")
    assert response.status_code == 422, response.content
    event.refresh_from_db()
    assert [e["question"] for e in event.faq] == ["Question 1?"]
