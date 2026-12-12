"""An RSVP answers 404, not 500, when the event is deleted before the eligibility read (#1864)."""

import typing as t

import pytest
from django.http import Http404
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP
from events.service.event_manager import EventManager

pytestmark = pytest.mark.django_db


def test_manager_for_an_event_deleted_after_the_load_raises_404(
    nonmember_user: RevelUser, rsvp_only_public_event: Event
) -> None:
    """The caller keeps a stale instance; the eligibility re-read finds the row gone."""
    Event.objects.filter(pk=rsvp_only_public_event.pk).delete()

    with pytest.raises(Http404):
        EventManager(nonmember_user, rsvp_only_public_event)


def test_rsvp_route_answers_404_when_event_is_deleted_before_the_eligibility_read(
    nonmember_client: Client, rsvp_only_public_event: Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route loads the event, a concurrent delete commits, then the manager is built."""

    class DeletingManager(EventManager):
        def __init__(self, user: RevelUser, event: Event) -> None:
            Event.objects.filter(pk=event.pk).delete()
            super().__init__(user, event)

    monkeypatch.setattr("events.controllers.event_public.attendance.EventManager", DeletingManager)
    url = reverse("api:rsvp_event", kwargs={"event_id": rsvp_only_public_event.pk, "answer": "yes"})

    response = t.cast(t.Any, nonmember_client.post(url, content_type="application/json"))

    assert response.status_code == 404
    assert "detail" in response.json()
    assert EventRSVP.objects.count() == 0
