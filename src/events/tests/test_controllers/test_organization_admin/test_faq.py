"""Tests for the organization FAQ list endpoint and the org admin detail ETag (#1801)."""

import typing as t

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from common.concurrency import etag_for
from events.models import Organization, OrganizationStaff

pytestmark = pytest.mark.django_db


def _put(client: Client, org: Organization, entries: list[dict[str, str]], if_match: str | None = None) -> t.Any:
    url = reverse("api:update_organization_faq", kwargs={"slug": org.slug})
    headers = None if if_match is None else {"If-Match": if_match}
    return client.put(url, data=orjson.dumps({"entries": entries}), content_type="application/json", headers=headers)


def _entry(i: int = 1) -> dict[str, str]:
    return {"question": f"Question {i}?", "answer": f"Answer {i}"}


def _admin_get(client: Client, org: Organization) -> t.Any:
    response = client.get(reverse("api:get_organization_admin", kwargs={"slug": org.slug}))
    assert response.status_code == 200, response.content
    return response


def test_owner_replaces_list_in_order(organization_owner_client: Client, organization: Organization) -> None:
    response = _put(organization_owner_client, organization, [_entry(2), _entry(1)])
    assert response.status_code == 200, response.content
    assert [e["question"] for e in response.json()["faq"]] == ["Question 2?", "Question 1?"]
    organization.refresh_from_db()
    assert [e["answer"] for e in organization.faq] == ["Answer 2", "Answer 1"]


def test_second_put_replaces_and_empty_clears(organization_owner_client: Client, organization: Organization) -> None:
    assert _put(organization_owner_client, organization, [_entry(1), _entry(2)]).status_code == 200
    assert _put(organization_owner_client, organization, [_entry(3)]).status_code == 200
    organization.refresh_from_db()
    assert [e["question"] for e in organization.faq] == ["Question 3?"]
    assert _put(organization_owner_client, organization, []).status_code == 200
    organization.refresh_from_db()
    assert organization.faq == []


def test_answer_is_sanitized(organization_owner_client: Client, organization: Organization) -> None:
    entry = {"question": "Q?", "answer": "<script>alert(1)</script>**bold**"}
    assert _put(organization_owner_client, organization, [entry]).status_code == 200
    organization.refresh_from_db()
    assert "<script>" not in organization.faq[0]["answer"]
    assert "**bold**" in organization.faq[0]["answer"]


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
    organization_owner_client: Client, organization: Organization, entries: list[dict[str, str]]
) -> None:
    assert _put(organization_owner_client, organization, entries).status_code == 422
    organization.refresh_from_db()
    assert organization.faq == []


def test_staff_without_permission_forbidden(
    organization_staff_client: Client, staff_member: OrganizationStaff, organization: Organization
) -> None:
    perms = staff_member.permissions
    perms["default"]["edit_organization"] = False
    staff_member.permissions = perms
    staff_member.save()
    assert _put(organization_staff_client, organization, [_entry()]).status_code == 403


def test_member_forbidden(member_client: Client, organization: Organization) -> None:
    assert _put(member_client, organization, [_entry()]).status_code == 403


def test_anonymous_unauthorized(client: Client, organization: Organization) -> None:
    assert _put(client, organization, [_entry()]).status_code == 401


def test_admin_detail_has_etag_and_faq(organization_owner_client: Client, organization: Organization) -> None:
    assert _put(organization_owner_client, organization, [_entry()]).status_code == 200
    response = _admin_get(organization_owner_client, organization)
    organization.refresh_from_db()
    assert response["ETag"] == etag_for(organization)
    assert response.json()["faq"] == [_entry()]


def test_stale_if_match_is_412_and_writes_nothing(
    organization_owner_client: Client, organization: Organization
) -> None:
    etag = str(_admin_get(organization_owner_client, organization)["ETag"])
    assert _put(organization_owner_client, organization, [_entry(1)], if_match=etag).status_code == 200
    response = _put(organization_owner_client, organization, [_entry(2)], if_match=etag)
    assert response.status_code == 412
    assert response.json()["code"] == "precondition_failed"
    organization.refresh_from_db()
    assert [e["question"] for e in organization.faq] == ["Question 1?"]


def test_matching_if_match_succeeds_with_new_etag(
    organization_owner_client: Client, organization: Organization
) -> None:
    etag = str(_admin_get(organization_owner_client, organization)["ETag"])
    response = _put(organization_owner_client, organization, [_entry()], if_match=etag)
    assert response.status_code == 200
    organization.refresh_from_db()
    assert response["ETag"] != etag
    assert response["ETag"] == etag_for(organization)


def test_public_detail_contains_faq(organization_owner_client: Client, organization: Organization) -> None:
    assert _put(organization_owner_client, organization, [_entry()]).status_code == 200
    response = organization_owner_client.get(
        reverse("api:get_organization_by_id", kwargs={"organization_id": organization.pk})
    )
    assert response.status_code == 200, response.content
    assert response.json()["faq"] == [_entry()]


def test_dashboard_list_does_not_carry_faq(organization_owner_client: Client, organization: Organization) -> None:
    """The FAQ is detail-only: list pages stay small (up to 50 entries per organization otherwise)."""
    assert _put(organization_owner_client, organization, [_entry()]).status_code == 200
    response = organization_owner_client.get(reverse("api:dashboard_organizations"))
    assert response.status_code == 200, response.content
    items = response.json()["results"]
    assert any(item["id"] == str(organization.pk) for item in items)
    assert all("faq" not in item for item in items)


def test_faq_put_response_has_no_admin_only_fields(
    organization_owner_client: Client, organization: Organization
) -> None:
    """The route is app-token reachable, so it returns the public schema even to a session (R-101)."""
    response = _put(organization_owner_client, organization, [_entry()])
    assert response.status_code == 200, response.content
    assert response.json()["faq"] == [_entry()]
    assert "vat_id" not in response.json()
    assert "stripe_account_id" not in response.json()
