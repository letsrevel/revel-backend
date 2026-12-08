"""#1772: markdown text is stored and served as typed (no ``&amp;`` / ``&lt;`` / ``&gt;``)."""

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import Event

pytestmark = pytest.mark.django_db

TEXT = "A & B < C > D"


def test_model_round_trip_keeps_text_as_typed(event: Event) -> None:
    event.description = "A & B < C"
    event.save()
    event.refresh_from_db()
    assert event.description == "A & B < C"
    event.save()
    event.refresh_from_db()
    assert event.description == "A & B < C"


def test_api_round_trip_keeps_text_as_typed(organization_owner_client: Client, event: Event) -> None:
    edit = reverse("api:edit_event", kwargs={"event_id": event.pk})
    for _ in range(2):
        response = organization_owner_client.put(
            edit, data=orjson.dumps({"description": TEXT}), content_type="application/json"
        )
        assert response.status_code == 200, response.content
        fetched = organization_owner_client.get(reverse("api:get_event_admin", kwargs={"event_id": event.pk}))
        assert fetched.status_code == 200
        description = fetched.json()["description"]
        assert description == TEXT
        assert "&amp;" not in description
