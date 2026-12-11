"""The RSVP route answers 404 when the event is deleted after the route loaded it (#1824)."""

import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from events.service.event_manager import EventManager

pytestmark = pytest.mark.django_db


def test_rsvp_to_an_event_deleted_after_the_load_answers_404(
    nonmember_client: Client, rsvp_only_public_event: Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route loads the event, then a concurrent delete commits, then the manager runs."""

    class DeletingManager(EventManager):
        def __init__(self, user: RevelUser, event: Event) -> None:
            super().__init__(user, event)
            Event.objects.filter(pk=event.pk).delete()

    monkeypatch.setattr("events.controllers.event_public.attendance.EventManager", DeletingManager)
    url = reverse("api:rsvp_event", kwargs={"event_id": rsvp_only_public_event.pk, "answer": "yes"})

    response = t.cast(t.Any, nonmember_client.post(url, content_type="application/json"))

    assert response.status_code == 404
    assert EventRSVP.objects.count() == 0
