"""Query-param datetimes with an offset Postgres cannot store answer 422, not 500 (#1927)."""

import pytest
from django.test.client import Client
from django.urls import reverse

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("param", ["date", "start_after", "start_before"])
@pytest.mark.parametrize("name", ["list_events", "calendar_events"])
def test_unstorable_offset_is_422(client: Client, name: str, param: str) -> None:
    response = client.get(reverse(f"api:{name}"), {param: "2026-01-01T00:00:00+23:00"})
    assert response.status_code == 422, response.content


def test_normal_offset_still_works(client: Client) -> None:
    response = client.get(reverse("api:list_events"), {"start_after": "2026-01-01T00:00:00+02:00"})
    assert response.status_code == 200, response.content
