"""The staff RSVP route answers 404 when the event is deleted after the route loaded it (#1824)."""

import typing as t

import orjson
import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Event, EventRSVP, OrganizationMember
from events.service import rsvp_admin_service

pytestmark = pytest.mark.django_db


def test_admin_create_rsvp_on_an_event_deleted_after_the_load_answers_404(
    organization_owner_client: Client,
    event: Event,
    member_user: RevelUser,
    organization_membership: OrganizationMember,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route loads the event, then a concurrent delete commits, then the service runs."""
    real_upsert = rsvp_admin_service.upsert_rsvp

    def deleting_upsert(event: Event, user: RevelUser, status: str, note: str) -> EventRSVP:
        Event.objects.filter(pk=event.pk).delete()
        return real_upsert(event, user, status, note)

    monkeypatch.setattr("events.controllers.event_admin.rsvps.rsvp_admin_service.upsert_rsvp", deleting_upsert)
    url = reverse("api:create_rsvp", kwargs={"event_id": event.pk})
    payload = {"user_id": str(member_user.id), "status": EventRSVP.RsvpStatus.YES, "note": ""}

    response = t.cast(
        t.Any, organization_owner_client.post(url, data=orjson.dumps(payload), content_type="application/json")
    )

    assert response.status_code == 404
    assert EventRSVP.objects.count() == 0
