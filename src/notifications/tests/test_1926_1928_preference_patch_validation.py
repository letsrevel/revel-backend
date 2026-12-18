"""PATCH /notification-preferences answers 4xx, never 500, for null and tz-aware input (#1926, #1928)."""

import json

import pytest
from django.test.client import Client
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser

pytestmark = pytest.mark.django_db

URL = "/api/notification-preferences"


@pytest.fixture
def client(user: RevelUser) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "field",
    [
        "silence_all_notifications",
        "enabled_channels",
        "digest_frequency",
        "digest_send_time",
        "event_reminders_enabled",
        "notification_type_settings",
    ],
)
def test_null_is_422(client: Client, field: str) -> None:
    response = client.patch(URL, data=json.dumps({field: None}), content_type="application/json")
    assert response.status_code == 422, response.content


def test_tz_aware_digest_send_time_is_422(client: Client) -> None:
    response = client.patch(URL, data=json.dumps({"digest_send_time": "00:00:00Z"}), content_type="application/json")
    assert response.status_code == 422, response.content


def test_naive_digest_send_time_still_works(client: Client) -> None:
    response = client.patch(URL, data=json.dumps({"digest_send_time": "08:30:00"}), content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["digest_send_time"] == "08:30:00"
