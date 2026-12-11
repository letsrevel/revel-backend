"""Tests for the event series FAQ list endpoint and the series detail ETag (#1801)."""

import typing as t

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from common.concurrency import etag_for
from events.models import EventSeries, OrganizationStaff

pytestmark = pytest.mark.django_db


def _put(client: Client, series: EventSeries, entries: list[dict[str, str]], if_match: str | None = None) -> t.Any:
    url = reverse("api:update_event_series_faq", kwargs={"series_id": series.pk})
    headers = None if if_match is None else {"If-Match": if_match}
    return client.put(url, data=orjson.dumps({"entries": entries}), content_type="application/json", headers=headers)


def _entry(i: int = 1) -> dict[str, str]:
    return {"question": f"Question {i}?", "answer": f"Answer {i}"}


def _detail_etag(client: Client, series: EventSeries) -> str:
    response = client.get(reverse("api:get_event_series", kwargs={"series_id": series.pk}))
    assert response.status_code == 200, response.content
    return str(response["ETag"])


def test_owner_replaces_list_in_order(organization_owner_client: Client, event_series: EventSeries) -> None:
    response = _put(organization_owner_client, event_series, [_entry(2), _entry(1)])
    assert response.status_code == 200, response.content
    assert [e["question"] for e in response.json()["faq"]] == ["Question 2?", "Question 1?"]
    event_series.refresh_from_db()
    assert [e["answer"] for e in event_series.faq] == ["Answer 2", "Answer 1"]


def test_second_put_replaces_and_empty_clears(organization_owner_client: Client, event_series: EventSeries) -> None:
    assert _put(organization_owner_client, event_series, [_entry(1), _entry(2)]).status_code == 200
    assert _put(organization_owner_client, event_series, [_entry(3)]).status_code == 200
    event_series.refresh_from_db()
    assert [e["question"] for e in event_series.faq] == ["Question 3?"]
    assert _put(organization_owner_client, event_series, []).status_code == 200
    event_series.refresh_from_db()
    assert event_series.faq == []


def test_answer_is_sanitized(organization_owner_client: Client, event_series: EventSeries) -> None:
    entry = {"question": "Q?", "answer": "<script>alert(1)</script>**bold**"}
    assert _put(organization_owner_client, event_series, [entry]).status_code == 200
    event_series.refresh_from_db()
    assert "<script>" not in event_series.faq[0]["answer"]
    assert "**bold**" in event_series.faq[0]["answer"]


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
    organization_owner_client: Client, event_series: EventSeries, entries: list[dict[str, str]]
) -> None:
    assert _put(organization_owner_client, event_series, entries).status_code == 422
    event_series.refresh_from_db()
    assert event_series.faq == []


def test_staff_without_permission_forbidden(
    organization_staff_client: Client, staff_member: OrganizationStaff, event_series: EventSeries
) -> None:
    perms = staff_member.permissions
    perms["default"]["edit_event_series"] = False
    staff_member.permissions = perms
    staff_member.save()
    assert _put(organization_staff_client, event_series, [_entry()]).status_code == 403


def test_member_forbidden(member_client: Client, event_series: EventSeries) -> None:
    assert _put(member_client, event_series, [_entry()]).status_code == 403


def test_anonymous_unauthorized(client: Client, event_series: EventSeries) -> None:
    assert _put(client, event_series, [_entry()]).status_code == 401


def test_stale_if_match_is_412_and_writes_nothing(organization_owner_client: Client, event_series: EventSeries) -> None:
    etag = _detail_etag(organization_owner_client, event_series)
    assert _put(organization_owner_client, event_series, [_entry(1)], if_match=etag).status_code == 200
    response = _put(organization_owner_client, event_series, [_entry(2)], if_match=etag)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    event_series.refresh_from_db()
    assert [e["question"] for e in event_series.faq] == ["Question 1?"]


def test_matching_if_match_succeeds_with_new_etag(organization_owner_client: Client, event_series: EventSeries) -> None:
    etag = _detail_etag(organization_owner_client, event_series)
    response = _put(organization_owner_client, event_series, [_entry()], if_match=etag)
    assert response.status_code == 200
    event_series.refresh_from_db()
    assert response["ETag"] != etag
    assert response["ETag"] == etag_for(event_series)


def test_detail_get_contains_faq_and_etag(organization_owner_client: Client, event_series: EventSeries) -> None:
    assert _put(organization_owner_client, event_series, [_entry()]).status_code == 200
    by_id = organization_owner_client.get(reverse("api:get_event_series", kwargs={"series_id": event_series.pk}))
    assert by_id.status_code == 200, by_id.content
    assert by_id.json()["faq"] == [_entry()]
    assert by_id["ETag"] == etag_for(EventSeries.objects.get(pk=event_series.pk))
    by_slugs = organization_owner_client.get(
        reverse(
            "api:get_event_series_by_slugs",
            kwargs={"org_slug": event_series.organization.slug, "series_slug": event_series.slug},
        )
    )
    assert by_slugs.status_code == 200, by_slugs.content
    assert by_slugs["ETag"] == by_id["ETag"]


def test_dashboard_list_does_not_carry_faq(organization_owner_client: Client, event_series: EventSeries) -> None:
    """The FAQ is detail-only: list pages stay small (up to 50 entries per series otherwise)."""
    assert _put(organization_owner_client, event_series, [_entry()]).status_code == 200
    response = organization_owner_client.get(reverse("api:dashboard_event_series"))
    assert response.status_code == 200, response.content
    items = response.json()["results"]
    assert any(item["id"] == str(event_series.pk) for item in items)
    assert all("faq" not in item for item in items)
