"""Tests for waitlist endpoints."""

import contextlib
import datetime as dt
import typing as t
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import Blacklist, Event, EventRSVP, EventWaitList, Ticket

pytestmark = pytest.mark.django_db


@contextlib.contextmanager
def _force_lookup_misses(manager: t.Any, count: int) -> t.Iterator[None]:
    """Make the first ``count`` ``manager.filter(...)`` calls return an empty queryset.

    Simulates a concurrent winner that committed *after* our own pre-checks ran,
    so the create is still attempted and the uniqueness race really fires.
    Mirrors ``common/tests/test_utils.py::force_first_lookup_miss``.
    """
    calls = 0
    real_filter = manager.filter

    def fake_filter(*args: t.Any, **kwargs: t.Any) -> t.Any:
        nonlocal calls
        calls += 1
        if calls <= count:
            return manager.none()
        return real_filter(*args, **kwargs)

    with mock.patch.object(manager, "filter", side_effect=fake_filter):
        yield


# ===== Tests for POST /events/{event_id}/waitlist/join =====


def _give(event: Event, user: RevelUser, kind: str) -> None:
    """Give the user an RSVP (``yes``/``maybe``/``no``) or a ticket (a ticket status)."""
    if kind in EventRSVP.RsvpStatus.values:
        EventRSVP.objects.create(event=event, user=user, status=kind)
        return
    tier = event.ticket_tiers.first()
    assert tier is not None
    Ticket.objects.create(event=event, user=user, tier=tier, guest_name="Guest", status=kind)


class TestJoinWaitlistWithAPlace:
    """A person who already has a place cannot join the waitlist."""

    @staticmethod
    def _setup(event: Event, member: RevelUser, other: RevelUser, kind: str, *, full: bool) -> str:
        """Set the event mode from ``kind``, optionally fill it, and return the join URL."""
        event.requires_ticket = kind not in EventRSVP.RsvpStatus.values
        event.waitlist_open = True
        event.max_attendees = 1 if full else 10
        event.save()
        if full:
            _give(event, other, Ticket.TicketStatus.ACTIVE if event.requires_ticket else EventRSVP.RsvpStatus.YES)
        _give(event, member, kind)
        return reverse("api:join_waitlist", kwargs={"event_id": event.pk})

    @pytest.mark.parametrize("full", [True, False])
    @pytest.mark.parametrize(
        "kind",
        [
            EventRSVP.RsvpStatus.YES,
            Ticket.TicketStatus.ACTIVE,
            Ticket.TicketStatus.CHECKED_IN,
            Ticket.TicketStatus.PENDING,
        ],
    )
    def test_person_with_a_place_is_rejected(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
        kind: str,
        full: bool,
    ) -> None:
        url = self._setup(public_event, member_user, nonmember_user, kind, full=full)

        with mock.patch("events.controllers.event_public.attendance.enqueue_waitlist_processing") as mocked:
            resp = member_client.post(url)

        assert resp.status_code == 400
        assert resp.json()["detail"] == "You are already attending this event."
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()
        mocked.assert_not_called()

    @pytest.mark.parametrize(
        "kind", [EventRSVP.RsvpStatus.MAYBE, EventRSVP.RsvpStatus.NO, Ticket.TicketStatus.CANCELLED]
    )
    def test_person_without_a_place_joins(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
        kind: str,
    ) -> None:
        url = self._setup(public_event, member_user, nonmember_user, kind, full=True)

        with mock.patch("events.controllers.event_public.attendance.enqueue_waitlist_processing"):
            resp = member_client.post(url)

        assert resp.status_code == 200
        assert EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    @pytest.mark.parametrize("kind", [EventRSVP.RsvpStatus.YES, Ticket.TicketStatus.ACTIVE])
    def test_place_at_another_event_does_not_count(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
        private_event: Event,
        kind: str,
    ) -> None:
        url = self._setup(public_event, member_user, nonmember_user, EventRSVP.RsvpStatus.NO, full=True)
        _give(private_event, member_user, kind)

        with mock.patch("events.controllers.event_public.attendance.enqueue_waitlist_processing"):
            resp = member_client.post(url)

        assert resp.status_code == 200

    def test_person_already_on_the_waitlist_keeps_the_idempotent_answer(
        self, member_client: Client, member_user: RevelUser, nonmember_user: RevelUser, public_event: Event
    ) -> None:
        url = self._setup(public_event, member_user, nonmember_user, EventRSVP.RsvpStatus.YES, full=True)
        EventWaitList.objects.create(event=public_event, user=member_user)

        resp = member_client.post(url)

        assert resp.status_code == 200
        assert resp.json()["message"] == "You are already on the waitlist for this event."


class TestJoinWaitlist:
    """Test joining the event waitlist."""

    @staticmethod
    def _make_event_full(event: Event, other_user: RevelUser) -> None:
        """Set the event to RSVP-mode with capacity 1 and add a YES RSVP from another user.

        The eligibility service counts attendees from prefetched data (tickets or RSVPs),
        so we need a real record — toggling ``attendee_count`` alone is not enough.
        """
        event.requires_ticket = False
        event.waitlist_open = True
        event.max_attendees = 1
        event.save()
        EventRSVP.objects.create(event=event, user=other_user, status=EventRSVP.RsvpStatus.YES)

    def test_join_waitlist_returns_409_when_event_has_capacity(
        self,
        member_client: Client,
        public_event: Event,
    ) -> None:
        """If the event has free capacity, the FE should refresh and register directly."""
        public_event.waitlist_open = True
        public_event.requires_ticket = False  # so capacity is counted via RSVPs (none)
        public_event.max_attendees = 10  # plenty of room
        public_event.save()

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        resp = member_client.post(url)
        assert resp.status_code == 409

    def test_join_waitlist_blocked_when_blacklisted(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Blacklisted user can't join the waitlist."""
        self._make_event_full(public_event, other_user=nonmember_user)
        Blacklist.objects.create(
            organization=public_event.organization,
            email=member_user.email,
            created_by=nonmember_user,
        )

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        resp = member_client.post(url)
        assert 400 <= resp.status_code < 500
        assert resp.status_code != 409  # not the capacity-conflict path
        # And the user was NOT added to the waitlist.
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_join_waitlist_full_event_succeeds_and_enqueues(
        self,
        member_client: Client,
        nonmember_user: RevelUser,
        public_event: Event,
    ) -> None:
        """The happy path: event is full, user joins, processing is enqueued."""
        self._make_event_full(public_event, other_user=nonmember_user)
        public_event.waitlist_time_window = dt.timedelta(hours=24)
        public_event.save()

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        with mock.patch("events.controllers.event_public.attendance.enqueue_waitlist_processing") as mocked:
            resp = member_client.post(url)
        assert resp.status_code == 200
        assert resp.json()["message"] == "Successfully joined the waitlist."
        mocked.assert_called_once_with(public_event.id)

    @pytest.mark.parametrize("race_exc", ["integrity", "validation"])
    def test_join_waitlist_race_returns_idempotent_message(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
        race_exc: str,
    ) -> None:
        """A row landing between the existence check and the create is idempotent, not an error.

        Both exception types a lost race can raise are covered against the *real*
        unique constraint (no exception mocking): ``ValidationError`` is what
        ``TimeStampedModel.save``'s ``full_clean`` (``validate_constraints``)
        raises when the racing row is already committed — the path that used to
        escape the old ``except IntegrityError`` and surface as a 400 ``{errors}``.
        Disabling ``full_clean`` lets the insert reach the database instead, so the
        race surfaces as a raw ``IntegrityError`` from the unique index.

        The winner is committed before the request, and the endpoint's own
        pre-checks are forced to miss it (mirroring a concurrent request that
        committed after we looked), so the create is really attempted.
        """
        self._make_event_full(public_event, other_user=nonmember_user)
        public_event.waitlist_time_window = dt.timedelta(hours=24)
        public_event.save()

        # The concurrent winner, already committed before our request runs.
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        # Two lookups precede the insert: the controller's early idempotency check
        # and the helper's own pre-check. Both must miss for the create to happen.
        patches: list[t.Any] = [_force_lookup_misses(EventWaitList.objects, 2)]
        if race_exc == "integrity":
            patches.append(mock.patch.object(EventWaitList, "full_clean", return_value=None))

        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            resp = member_client.post(url)

        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert "already" in body.get("message", "").lower()
        assert EventWaitList.objects.filter(event=public_event, user=member_user).count() == 1

    def test_join_waitlist_genuine_validation_error_is_not_swallowed(
        self,
        member_client: Client,
        nonmember_user: RevelUser,
        public_event: Event,
    ) -> None:
        """A ValidationError that is *not* a uniqueness race must not become a fake 200."""
        from django.core.exceptions import ValidationError

        self._make_event_full(public_event, other_user=nonmember_user)
        public_event.waitlist_time_window = dt.timedelta(hours=24)
        public_event.save()

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        with mock.patch(
            "events.controllers.event_public.attendance.models.EventWaitList.objects.create",
            side_effect=ValidationError("something else entirely"),
        ):
            resp = member_client.post(url)

        # Re-raised, so the global ValidationError handler answers 400 {errors}.
        assert resp.status_code == 400, resp.content
        assert "errors" in resp.json()

    def test_join_waitlist_idempotent_when_already_joined_full_event(
        self,
        member_client: Client,
        member_user: RevelUser,
        nonmember_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Already-joined users get the existing 200 'already on waitlist' message.

        Verifies idempotency even in the full-event case (eligibility must be skipped).
        """
        self._make_event_full(public_event, other_user=nonmember_user)
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})
        resp = member_client.post(url)
        assert resp.status_code == 200
        body = resp.json()
        assert "already" in body.get("message", "").lower()

    def test_join_waitlist_already_on_waitlist(
        self,
        member_client: Client,
        member_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Test joining waitlist when already on it.

        When a user attempts to join a waitlist they're already on,
        they should receive a message indicating they're already on the waitlist
        without creating a duplicate entry.
        """
        # Arrange
        public_event.waitlist_open = True
        public_event.save()
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.post(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "You are already on the waitlist for this event."

        # Verify no duplicate created
        assert EventWaitList.objects.filter(event=public_event, user=member_user).count() == 1

    def test_join_waitlist_not_open(
        self,
        member_client: Client,
        public_event: Event,
    ) -> None:
        """Test joining waitlist when it's not open.

        When attempting to join a waitlist that is not open,
        the request should be rejected with a 400 error.
        """
        # Arrange
        public_event.waitlist_open = False
        public_event.save()

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.post(url)

        # Assert
        assert response.status_code == 400
        # HttpError in Django Ninja returns the message directly as a string
        data = response.json()
        assert "This event does not have an open waitlist" in str(data)

    def test_join_waitlist_unauthenticated(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """Test that unauthenticated users cannot join waitlist.

        When an unauthenticated user attempts to join a waitlist,
        the request should be rejected with a 401 error.
        """
        # Arrange
        public_event.waitlist_open = True
        public_event.save()

        url = reverse("api:join_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = client.post(url)

        # Assert
        assert response.status_code == 401

    def test_join_waitlist_event_not_found(
        self,
        member_client: Client,
    ) -> None:
        """Test joining waitlist for non-existent event.

        When attempting to join a waitlist for a non-existent event,
        the request should be rejected with a 404 error.
        """
        # Arrange
        import uuid

        fake_uuid = uuid.uuid4()
        url = reverse("api:join_waitlist", kwargs={"event_id": fake_uuid})

        # Act
        response = member_client.post(url)

        # Assert
        assert response.status_code == 404


# ===== Tests for DELETE /events/{event_id}/waitlist/leave =====


class TestLeaveWaitlist:
    """Test leaving the event waitlist."""

    def test_leave_waitlist_success(
        self,
        member_client: Client,
        member_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Test successfully leaving an event waitlist.

        When a user leaves a waitlist for an event with an open waitlist,
        they should be removed from the waitlist and receive a success message.
        """
        # Arrange
        public_event.waitlist_open = True
        public_event.save()
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:leave_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.delete(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Successfully left the waitlist."

        # Verify database state
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_leave_waitlist_not_on_waitlist(
        self,
        member_client: Client,
        member_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Test leaving waitlist when not on it.

        When a user attempts to leave a waitlist they're not on,
        they should receive a success message (idempotent operation).
        """
        # Arrange
        public_event.waitlist_open = True
        public_event.save()

        url = reverse("api:leave_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.delete(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Successfully left the waitlist."

        # Verify no entry exists
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_leave_waitlist_not_open(
        self,
        member_client: Client,
        member_user: RevelUser,
        public_event: Event,
    ) -> None:
        """Test leaving waitlist when it's not open.

        When attempting to leave a waitlist that is not open,
        the request should be rejected with a 400 error.
        """
        # Arrange
        public_event.waitlist_open = False
        public_event.save()
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:leave_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.delete(url)

        # Assert
        assert response.status_code == 400
        # HttpError in Django Ninja returns the message directly as a string
        data = response.json()
        assert "This event does not have an open waitlist" in str(data)

        # Verify user is still on waitlist
        assert EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_leave_waitlist_unauthenticated(
        self,
        client: Client,
        public_event: Event,
    ) -> None:
        """Test that unauthenticated users cannot leave waitlist.

        When an unauthenticated user attempts to leave a waitlist,
        the request should be rejected with a 401 error.
        """
        # Arrange
        public_event.waitlist_open = True
        public_event.save()

        url = reverse("api:leave_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = client.delete(url)

        # Assert
        assert response.status_code == 401

    def test_leave_waitlist_event_not_found(
        self,
        member_client: Client,
    ) -> None:
        """Test leaving waitlist for non-existent event.

        When attempting to leave a waitlist for a non-existent event,
        the request should be rejected with a 404 error.
        """
        # Arrange
        import uuid

        fake_uuid = uuid.uuid4()
        url = reverse("api:leave_waitlist", kwargs={"event_id": fake_uuid})

        # Act
        response = member_client.delete(url)

        # Assert
        assert response.status_code == 404


# ===== Tests for GET /event-admin/{event_id}/waitlist =====


class TestListWaitlist:
    """Test listing waitlist entries."""

    def test_list_waitlist_as_owner(
        self,
        organization_owner_client: Client,
        public_event: Event,
        member_user: RevelUser,
        nonmember_user: RevelUser,
    ) -> None:
        """Test event owner can list all waitlist entries.

        Event owners should be able to see all users on the waitlist,
        ordered by join time (FIFO), with user details included.
        """
        # Arrange
        entry1 = EventWaitList.objects.create(event=public_event, user=member_user)
        entry2 = EventWaitList.objects.create(event=public_event, user=nonmember_user)

        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = organization_owner_client.get(url)

        # Assert
        assert response.status_code == 200
        data = response.json()

        assert data["count"] == 2
        assert len(data["results"]) == 2

        # Verify ordering (FIFO - oldest first)
        assert data["results"][0]["id"] == str(entry1.pk)
        assert data["results"][0]["user"]["email"] == member_user.email
        assert data["results"][1]["id"] == str(entry2.pk)
        assert data["results"][1]["user"]["email"] == nonmember_user.email

    def test_list_waitlist_as_staff_with_permission(
        self,
        organization_staff_client: Client,
        public_event: Event,
        member_user: RevelUser,
    ) -> None:
        """Test staff with invite_to_event permission can list waitlist.

        Staff members with the invite_to_event permission should be able
        to view the waitlist entries.
        """
        # Arrange
        EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = organization_staff_client.get(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1

    def test_list_waitlist_unauthorized(
        self,
        member_client: Client,
        public_event: Event,
    ) -> None:
        """Test that regular members cannot list waitlist.

        Regular members without admin permissions should receive
        a 403 error when trying to view the waitlist.
        """
        # Arrange
        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = member_client.get(url)

        # Assert
        assert response.status_code == 403

    def test_list_waitlist_empty(
        self,
        organization_owner_client: Client,
        public_event: Event,
    ) -> None:
        """Test listing waitlist when it's empty.

        When there are no users on the waitlist, the endpoint should
        return an empty list with count 0.
        """
        # Arrange
        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = organization_owner_client.get(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 0
        assert len(data["results"]) == 0

    def test_list_waitlist_pagination(
        self,
        organization_owner_client: Client,
        public_event: Event,
        revel_user_factory: RevelUserFactory,
    ) -> None:
        """Test waitlist pagination works correctly.

        The waitlist endpoint should support pagination with a page size of 20.
        """
        # Arrange - Create 25 waitlist entries
        for _ in range(25):
            user = revel_user_factory()
            EventWaitList.objects.create(event=public_event, user=user)

        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act - Get first page
        response = organization_owner_client.get(url)

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 25
        assert len(data["results"]) == 20  # Default page size

        # Act - Get second page
        response_page2 = organization_owner_client.get(url, {"page": 2})

        # Assert
        assert response_page2.status_code == 200
        data_page2 = response_page2.json()
        assert len(data_page2["results"]) == 5  # Remaining entries

    def test_list_waitlist_search_by_email(
        self,
        organization_owner_client: Client,
        public_event: Event,
        revel_user_factory: RevelUserFactory,
    ) -> None:
        """Test searching waitlist by user email.

        The waitlist endpoint should support searching by user email.
        """
        # Arrange
        EventWaitList.objects.all().delete()
        user1 = revel_user_factory(email="john@example.com", first_name="John", last_name="Doe")
        user2 = revel_user_factory(email="jane@example.com", first_name="Jane", last_name="Smith")
        EventWaitList.objects.create(event=public_event, user=user1)
        EventWaitList.objects.create(event=public_event, user=user2)

        url = reverse("api:list_waitlist", kwargs={"event_id": public_event.pk})

        # Act
        response = organization_owner_client.get(url, {"search": "john"})

        # Assert
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["user"]["email"] == "john@example.com"


# ===== Tests for DELETE /event-admin/{event_id}/waitlist/{waitlist_id} =====


class TestDeleteWaitlistEntry:
    """Test removing users from the waitlist."""

    def test_delete_waitlist_entry_as_owner(
        self,
        organization_owner_client: Client,
        public_event: Event,
        member_user: RevelUser,
    ) -> None:
        """Test event owner can remove users from waitlist.

        Event owners should be able to manually remove users from the waitlist.
        The entry should be deleted from the database.
        """
        # Arrange
        entry = EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse(
            "api:delete_waitlist_entry",
            kwargs={"event_id": public_event.pk, "waitlist_id": entry.pk},
        )

        # Act
        response = organization_owner_client.delete(url)

        # Assert
        assert response.status_code == 204

        # Verify database state
        assert not EventWaitList.objects.filter(pk=entry.pk).exists()

    def test_delete_waitlist_entry_as_staff_with_permission(
        self,
        organization_staff_client: Client,
        public_event: Event,
        member_user: RevelUser,
    ) -> None:
        """Test staff with invite_to_event permission can remove from waitlist.

        Staff members with the invite_to_event permission should be able
        to remove users from the waitlist.
        """
        # Arrange
        entry = EventWaitList.objects.create(event=public_event, user=member_user)

        url = reverse(
            "api:delete_waitlist_entry",
            kwargs={"event_id": public_event.pk, "waitlist_id": entry.pk},
        )

        # Act
        response = organization_staff_client.delete(url)

        # Assert
        assert response.status_code == 204
        assert not EventWaitList.objects.filter(pk=entry.pk).exists()

    def test_delete_waitlist_entry_unauthorized(
        self,
        member_client: Client,
        public_event: Event,
        nonmember_user: RevelUser,
    ) -> None:
        """Test that regular members cannot remove from waitlist.

        Regular members without admin permissions should receive
        a 403 error when trying to delete waitlist entries.
        """
        # Arrange
        entry = EventWaitList.objects.create(event=public_event, user=nonmember_user)

        url = reverse(
            "api:delete_waitlist_entry",
            kwargs={"event_id": public_event.pk, "waitlist_id": entry.pk},
        )

        # Act
        response = member_client.delete(url)

        # Assert
        assert response.status_code == 403

        # Verify entry still exists
        assert EventWaitList.objects.filter(pk=entry.pk).exists()

    def test_delete_waitlist_entry_not_found(
        self,
        organization_owner_client: Client,
        public_event: Event,
    ) -> None:
        """Test deleting non-existent waitlist entry.

        When attempting to delete a waitlist entry that doesn't exist,
        the request should be rejected with a 404 error.
        """
        # Arrange
        import uuid

        fake_uuid = uuid.uuid4()
        url = reverse(
            "api:delete_waitlist_entry",
            kwargs={"event_id": public_event.pk, "waitlist_id": fake_uuid},
        )

        # Act
        response = organization_owner_client.delete(url)

        # Assert
        assert response.status_code == 404

    def test_delete_waitlist_entry_wrong_event(
        self,
        organization_owner_client: Client,
        public_event: Event,
        members_only_event: Event,
        member_user: RevelUser,
    ) -> None:
        """Test deleting waitlist entry from wrong event.

        When attempting to delete a waitlist entry using a different event ID,
        the request should be rejected with a 404 error.
        """
        # Arrange - Create entry for public_event
        entry = EventWaitList.objects.create(event=public_event, user=member_user)

        # Try to delete using members_only_event URL
        url = reverse(
            "api:delete_waitlist_entry",
            kwargs={"event_id": members_only_event.pk, "waitlist_id": entry.pk},
        )

        # Act
        response = organization_owner_client.delete(url)

        # Assert
        assert response.status_code == 404

        # Verify entry still exists
        assert EventWaitList.objects.filter(pk=entry.pk).exists()
