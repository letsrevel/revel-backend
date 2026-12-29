"""Tests for event invitation request management endpoints."""

import pytest
from django.test.client import Client
from django.urls import reverse

from events.models import EventInvitationRequest

pytestmark = pytest.mark.django_db


# --- Tests for POST /event-admin/{event_id}/invitation-request/{request_id}/{decision} ---


def test_decide_invitation_request_approve(
    organization_owner_client: Client, event_invitation_request: EventInvitationRequest
) -> None:
    """Test approving an invitation request."""
    url = reverse(
        "api:approve_invitation_request",
        kwargs={
            "event_id": event_invitation_request.event.pk,
            "request_id": event_invitation_request.pk,
        },
    )
    response = organization_owner_client.post(url)
    assert response.status_code == 204
    event_invitation_request.refresh_from_db()
    assert event_invitation_request.status == EventInvitationRequest.InvitationRequestStatus.APPROVED
