"""Tests for invitation request endpoints."""

import json
import random
import string
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events import models
from events.models import Event

pytestmark = pytest.mark.django_db


# --- Tests for POST /events/{event_id}/invitation-requests ---


def test_request_invitation_success(nonmember_client: Client, public_event: Event) -> None:
    """Test that a user can successfully request an invitation to a private event."""
    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    payload = {"message": "Please let me in!"}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 201
    data = response.json()
    assert data["message"] == "Please let me in!"
    assert models.EventInvitationRequest.objects.filter(event=public_event, user__username="nonmember_user").exists()


def test_request_invitation_duplicate_fails(
    nonmember_client: Client, nonmember_user: RevelUser, public_event: Event
) -> None:
    """Test that requesting an invitation twice for the same event fails."""
    # First request
    models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, message="First try")

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    payload = {"message": "Second try"}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    assert "You have already requested an invitation to this event" in response.json()["detail"]
    assert models.EventInvitationRequest.objects.count() == 1


def test_request_invitation_fails_after_deadline(nonmember_client: Client, public_event: Event) -> None:
    """Test that requesting an invitation fails when application deadline has passed."""
    public_event.apply_before = timezone.now() - timedelta(hours=1)
    public_event.save()

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    payload = {"message": "Please let me in!"}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 400
    assert "deadline has passed" in response.json()["detail"]
    assert models.EventInvitationRequest.objects.count() == 0


def test_request_invitation_succeeds_before_deadline(nonmember_client: Client, public_event: Event) -> None:
    """Test that requesting an invitation succeeds when deadline has not passed."""
    public_event.apply_before = timezone.now() + timedelta(hours=1)
    public_event.save()

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    payload = {"message": "Please let me in!"}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 201
    assert models.EventInvitationRequest.objects.count() == 1


def test_request_invitation_rejects_oversized_message(nonmember_client: Client, public_event: Event) -> None:
    """Test that an oversized invitation-request message is rejected by schema validation."""
    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    payload = {"message": "x" * 5000}
    response = nonmember_client.post(url, data=json.dumps(payload), content_type="application/json")

    assert response.status_code == 422
    assert models.EventInvitationRequest.objects.count() == 0


def test_invitation_request_accepts_long_message_at_model_level(nonmember_user: RevelUser, public_event: Event) -> None:
    """Pins the absence of a btree index on ``UserRequestMixin.message``.

    With ``db_index=True`` this insert fails with "index row size exceeds btree maximum 2704".
    The message is seeded random text because Postgres compresses index entries: a repetitive
    string would slip under the limit and the assertion would pass even with the index in place.
    The column is free-text, so the database must accept arbitrary lengths; length limits belong
    to the API schema, not the storage layer.
    """
    message = "".join(random.Random(17).choices(string.ascii_letters + string.digits, k=5000))

    request = models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, message=message)

    request.refresh_from_db()
    assert request.message == message


# --- Tests for GET /events/invitation-requests ---


def test_get_my_pending_invitation_requests_success(
    nonmember_client: Client, nonmember_user: RevelUser, private_event: Event, public_event: Event
) -> None:
    """Test that a user can retrieve their own pending invitation requests."""
    # Create two requests for the user
    request1 = models.EventInvitationRequest.objects.create(event=private_event, user=nonmember_user, message="Req 1")
    models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, message="Req 2")

    # Create a request for another user to ensure it's not included
    other_user = RevelUser.objects.create_user("otheruser")
    models.EventInvitationRequest.objects.create(event=private_event, user=other_user, message="Other user req")

    url = reverse("api:dashboard_invitation_requests")
    response = nonmember_client.get(url)

    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2
    results = data["results"]
    assert {r["id"] for r in results} == {
        str(request1.id),
        str(models.EventInvitationRequest.objects.get(event=public_event).id),
    }


def test_get_my_pending_invitation_requests_search_and_filter(
    nonmember_client: Client, nonmember_user: RevelUser, private_event: Event, public_event: Event
) -> None:
    """Test filtering and searching the user's pending invitation requests."""
    models.EventInvitationRequest.objects.create(event=private_event, user=nonmember_user, message="Looking for tech")
    models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, message="Looking for art")

    url = reverse("api:dashboard_invitation_requests")

    # Filter by event_id
    response = nonmember_client.get(url, {"event_id": str(private_event.pk)})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["event"]["id"] == str(private_event.pk)

    # Search by message content
    response = nonmember_client.get(url, {"search": "tech"})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["message"] == "Looking for tech"

    # Search by event name
    response = nonmember_client.get(url, {"search": public_event.name})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["event"]["name"] == public_event.name


def test_get_my_pending_invitation_requests_anonymous_fails(client: Client) -> None:
    """Test that an anonymous user cannot retrieve pending requests."""
    url = reverse("api:dashboard_invitation_requests")
    response = client.get(url)
    assert response.status_code == 401


def test_get_my_invitation_requests_status_filtering(
    nonmember_client: Client,
    nonmember_user: RevelUser,
    private_event: Event,
    public_event: Event,
    members_only_event: Event,
) -> None:
    """Test that status filtering defaults to pending but can show all statuses."""
    # Create requests with different statuses
    pending_req = models.EventInvitationRequest.objects.create(
        event=private_event,
        user=nonmember_user,
        message="Pending",
        status=models.EventInvitationRequest.InvitationRequestStatus.PENDING,
    )
    approved_req = models.EventInvitationRequest.objects.create(
        event=public_event,
        user=nonmember_user,
        message="Approved",
        status=models.EventInvitationRequest.InvitationRequestStatus.APPROVED,
    )
    rejected_req = models.EventInvitationRequest.objects.create(
        event=members_only_event,
        user=nonmember_user,
        message="Rejected",
        status=models.EventInvitationRequest.InvitationRequestStatus.REJECTED,
    )

    url = reverse("api:dashboard_invitation_requests")

    response = nonmember_client.get(url, {"status": "pending"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(pending_req.id)
    assert data["results"][0]["status"] == "pending"

    # Filter by approved
    response = nonmember_client.get(url, {"status": "approved"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(approved_req.id)
    assert data["results"][0]["status"] == "approved"

    # Filter by rejected
    response = nonmember_client.get(url, {"status": "rejected"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(rejected_req.id)
    assert data["results"][0]["status"] == "rejected"


# --- Tests for DELETE /events/invitation-requests/{request_id} ---


def _delete_url(request: models.EventInvitationRequest) -> str:
    """Return the withdraw URL of an invitation request."""
    return reverse("api:delete_invitation_request", kwargs={"request_id": request.pk})


def test_delete_rejected_request_fails_and_rejection_stays_final(
    nonmember_client: Client, nonmember_user: RevelUser, public_event: Event
) -> None:
    """A rejected request cannot be withdrawn, and a new request for the event is refused."""
    rejected = models.EventInvitationRequest.InvitationRequestStatus.REJECTED
    request = models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, status=rejected)

    response = nonmember_client.delete(_delete_url(request))

    assert response.status_code == 400
    assert response.json() == {"detail": "This invitation request has already been decided."}
    request.refresh_from_db()
    assert request.status == rejected

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    response = nonmember_client.post(url, data=json.dumps({"message": "Again"}), content_type="application/json")

    assert response.status_code == 400
    assert response.json() == {"detail": "Your invitation request was rejected."}
    assert list(models.EventInvitationRequest.objects.values_list("pk", "status")) == [(request.pk, rejected)]


def test_delete_approved_request_fails(
    nonmember_client: Client, nonmember_user: RevelUser, public_event: Event
) -> None:
    """An approved request cannot be withdrawn while the invitation exists."""
    approved = models.EventInvitationRequest.InvitationRequestStatus.APPROVED
    request = models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, status=approved)
    models.EventInvitation.objects.create(event=public_event, user=nonmember_user)

    response = nonmember_client.delete(_delete_url(request))

    assert response.status_code == 400
    assert response.json() == {"detail": "This invitation request has already been decided."}
    request.refresh_from_db()
    assert request.status == approved


def test_delete_approved_request_without_invitation_allows_a_new_request(
    nonmember_client: Client, nonmember_user: RevelUser, public_event: Event
) -> None:
    """After staff remove the invitation, the user can delete the approved request and ask again."""
    approved = models.EventInvitationRequest.InvitationRequestStatus.APPROVED
    request = models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user, status=approved)

    assert nonmember_client.delete(_delete_url(request)).status_code == 204

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    response = nonmember_client.post(url, data=json.dumps({"message": "Again"}), content_type="application/json")
    assert response.status_code == 201, response.content
    created = models.EventInvitationRequest.objects.get()
    assert created.status == models.EventInvitationRequest.InvitationRequestStatus.PENDING


def test_delete_pending_request_allows_a_new_request(
    nonmember_client: Client, nonmember_user: RevelUser, public_event: Event
) -> None:
    """A pending request can be withdrawn, and the user can then request again."""
    request = models.EventInvitationRequest.objects.create(event=public_event, user=nonmember_user)

    response = nonmember_client.delete(_delete_url(request))

    assert response.status_code == 204
    assert not models.EventInvitationRequest.objects.exists()

    url = reverse("api:create_invitation_request", kwargs={"event_id": public_event.pk})
    response = nonmember_client.post(url, data=json.dumps({"message": "Again"}), content_type="application/json")

    assert response.status_code == 201
    created = models.EventInvitationRequest.objects.get()
    assert (created.user, created.event, created.message) == (nonmember_user, public_event, "Again")
    assert created.status == models.EventInvitationRequest.InvitationRequestStatus.PENDING


def test_delete_another_users_request_returns_404(
    nonmember_client: Client, public_user: RevelUser, public_event: Event
) -> None:
    """A user cannot withdraw the request of another user."""
    request = models.EventInvitationRequest.objects.create(event=public_event, user=public_user)

    response = nonmember_client.delete(_delete_url(request))

    assert response.status_code == 404
    request.refresh_from_db()
    assert request.status == models.EventInvitationRequest.InvitationRequestStatus.PENDING
