"""A far UTC offset in a poll body answers 422, not 500 (#1940)."""

import typing as t

import pytest
from django.test.client import Client

from events.models.organization import Organization

pytestmark = pytest.mark.django_db


def test_far_offset_in_closes_at_is_422(owner_client: Client, organization: Organization) -> None:
    url = f"/api/polls/organizations/{organization.id}"
    payload: dict[str, t.Any] = {
        "name": "p",
        "vote_visibility": "public",
        "result_visibility": "public",
        "result_timing": "after_vote",
        "staff_anonymous": True,
        "public_anonymous": True,
        "closes_at": "2030-01-01T10:00:00+02:00",
    }
    assert owner_client.post(url, data=payload, content_type="application/json").status_code == 201

    payload["closes_at"] = "2030-01-01T10:00:00+23:00"
    response = owner_client.post(url, data=payload, content_type="application/json")
    assert response.status_code == 422, response.content
