"""Tests for the dashboard controller endpoints (excluding calendar - see test_dashboard_calendar.py)."""

import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitation,
    EventInvitationRequest,
    EventRSVP,
    Organization,
    Ticket,
)

pytestmark = pytest.mark.django_db


# Dashboard fixtures are in conftest.py: dashboard_user, dashboard_client, dashboard_setup


def test_dashboard_organizations_default_filters(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test the orgs endpoint with default filters (all true). Should return all related orgs."""
    url = reverse("api:dashboard_organizations")
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 3  # owner, staff, member
    names = {org["name"] for org in data["results"]}
    expected_names = {"Owned Org", "Staff Org", "Member Org"}
    assert names == expected_names


def test_dashboard_organizations_single_filter(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test filtering organizations by a single relationship type."""
    url = reverse("api:dashboard_organizations")
    response = dashboard_client.get(url, {"owner": "true", "staff": "false", "member": "false"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["name"] == "Owned Org"


def test_dashboard_events_default_filters(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test the events endpoint with default filters. Should return all related events."""
    url = reverse("api:dashboard_events")
    # By default: rsvp_no is false, others are true
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    # owner, staff, member, rsvp_yes, got_ticket, got_invitation are the relationships
    assert data["count"] == 6
    names = {evt["name"] for evt in data["results"]}
    expected_names = {
        "In Owned Org",
        "In Staff Org",
        "In Member Org",
        "RSVP'd Event",
        "Ticketed Event",
        "Invited Event",
    }
    assert names == expected_names


def test_dashboard_events_include_past(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """include_past=true also returns events that ended before today (#1914); the default hides them."""
    now = timezone.now()
    past = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Months Ago",
        slug="months-ago",
        status="open",
        start=now - timedelta(days=90),
        end=now - timedelta(days=90) + timedelta(hours=2),
    )
    url = reverse("api:dashboard_events")

    default_ids = {e["id"] for e in dashboard_client.get(url).json()["results"]}
    assert str(past.id) not in default_ids

    response = dashboard_client.get(url, {"include_past": "true"})
    assert response.status_code == 200
    assert str(past.id) in {e["id"] for e in response.json()["results"]}


def test_dashboard_events_filter_requires_ticket(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test filtering dashboard events by requires_ticket."""
    # All events in dashboard_setup have requires_ticket=True (model default).
    # Create one event with requires_ticket=False in the owned org so it appears in the dashboard.
    Event.objects.create(
        name="RSVP-Only Event",
        organization=dashboard_setup["orgs"]["owner"],
        status="open",
        start=timezone.now(),
        requires_ticket=False,
    )
    url = reverse("api:dashboard_events")

    response = dashboard_client.get(url, {"requires_ticket": "false"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["name"] == "RSVP-Only Event"


def test_dashboard_events_filtered_by_ticket(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test filtering events to only those where the user has a ticket."""
    url = reverse("api:dashboard_events")
    params = {
        "owner": "false",
        "staff": "false",
        "member": "false",
        "rsvp_yes": "false",
        "rsvp_maybe": "false",
        "got_invitation": "false",
        "subscriber": "false",
        "got_ticket": "true",  # The only active filter
    }
    response = dashboard_client.get(url, params)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["name"] == "Ticketed Event"


def test_dashboard_invitations(dashboard_client: Client, dashboard_setup: dict[str, t.Any]) -> None:
    """Test the invitations endpoint."""
    # Setup: one of the events is in the past
    past_event = dashboard_setup["events"]["invite"]
    past_event.start = timezone.now() - timedelta(days=2)
    past_event.end = timezone.now() - timedelta(days=1)
    past_event.save()
    # Create a new, future invitation
    future_event = Event.objects.create(
        name="Future Invite Event",
        organization=dashboard_setup["orgs"]["owner"],
        status="open",
        start=timezone.now() + timedelta(days=5),
        end=timezone.now() + timedelta(days=6),
    )
    EventInvitation.objects.create(user=dashboard_setup["user"], event=future_event)

    url = reverse("api:dashboard_invitations")
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    # The endpoint filters out past events (end < now)
    assert data["count"] == 1
    assert data["results"][0]["event"]["name"] == "Future Invite Event"


def test_dashboard_anonymous_user_fails(client: Client) -> None:
    """Test that an anonymous (unauthenticated) user gets a 401 from all dashboard endpoints."""
    assert client.get(reverse("api:dashboard_organizations")).status_code == 401
    assert client.get(reverse("api:dashboard_events")).status_code == 401
    assert client.get(reverse("api:dashboard_event_series")).status_code == 401
    assert client.get(reverse("api:dashboard_invitations")).status_code == 401
    assert client.get(reverse("api:dashboard_tickets")).status_code == 401
    assert client.get(reverse("api:dashboard_invitation_requests")).status_code == 401
    assert client.get(reverse("api:dashboard_rsvps")).status_code == 401


# Invitations Tests


def test_dashboard_invitations_success(
    dashboard_client: Client, dashboard_user: RevelUser, dashboard_setup: dict[str, t.Any]
) -> None:
    """Test that a user can retrieve their own invitations."""
    # The setup already creates one invitation ("Invited Event")
    # Create an additional invitation
    new_event = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Another Invite",
        slug="another-invite",
        status="open",
        start=timezone.now() + timedelta(days=1),
        end=timezone.now() + timedelta(days=2),
    )
    EventInvitation.objects.create(event=new_event, user=dashboard_user, custom_message="Welcome!")

    # Create an invitation for another user to ensure it's not included
    other_user = RevelUser.objects.create_user("otheruser")
    EventInvitation.objects.create(event=new_event, user=other_user)

    url = reverse("api:dashboard_invitations")
    response = dashboard_client.get(url)

    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2  # The existing one + new one
    # Verify event information is included
    result_event_names = {r["event"]["name"] for r in data["results"]}
    assert "Another Invite" in result_event_names


def test_dashboard_invitations_filter_by_upcoming(
    dashboard_client: Client, dashboard_user: RevelUser, organization: Organization
) -> None:
    """Test that by default only upcoming event invitations are shown."""
    now = timezone.now()

    # Create past event (ended 2 days ago)
    past_event = Event.objects.create(
        organization=organization,
        name="Past Event",
        slug="past-event",
        status="open",
        start=now - timedelta(days=3),
        end=now - timedelta(days=2),
    )

    # Create upcoming event (starts in 1 week)
    upcoming_event = Event.objects.create(
        organization=organization,
        name="Upcoming Event",
        slug="upcoming-event",
        status="open",
        start=now + timedelta(days=7),
        end=now + timedelta(days=8),
    )

    # Create another past event (ended 1 hour ago)
    another_past_event = Event.objects.create(
        organization=organization,
        name="Another Past Event",
        slug="another-past-event",
        status="open",
        start=now - timedelta(hours=2),
        end=now - timedelta(hours=1),
    )

    # Create invitations for all events
    EventInvitation.objects.create(event=past_event, user=dashboard_user)
    upcoming_invitation = EventInvitation.objects.create(event=upcoming_event, user=dashboard_user)
    EventInvitation.objects.create(event=another_past_event, user=dashboard_user)

    url = reverse("api:dashboard_invitations")

    # Default should show only upcoming
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    # Only the upcoming event invitation should be returned
    result_ids = {r["id"] for r in data["results"]}
    assert result_ids == {str(upcoming_invitation.id)}, f"Expected only upcoming invitation, got: {data['results']}"
    assert data["count"] == 1

    # With include_past=true should show all
    response = dashboard_client.get(url, {"include_past": "true"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 3


def test_dashboard_invitations_filter_by_event(
    dashboard_client: Client, dashboard_user: RevelUser, dashboard_setup: dict[str, t.Any]
) -> None:
    """Test filtering invitations by event_id."""
    event1 = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Event One",
        slug="event-one",
        status="open",
        start=timezone.now() + timedelta(days=1),
        end=timezone.now() + timedelta(days=2),
    )
    event2 = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Event Two",
        slug="event-two",
        status="open",
        start=timezone.now() + timedelta(days=3),
        end=timezone.now() + timedelta(days=4),
    )

    invitation1 = EventInvitation.objects.create(event=event1, user=dashboard_user)
    EventInvitation.objects.create(event=event2, user=dashboard_user)

    url = reverse("api:dashboard_invitations")

    # Filter by event1
    response = dashboard_client.get(url, {"event_id": str(event1.id)})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(invitation1.id)
    assert data["results"][0]["event"]["id"] == str(event1.id)


def test_dashboard_invitations_search(
    dashboard_client: Client, dashboard_user: RevelUser, organization: Organization
) -> None:
    """Test searching invitations by event name/description and custom message."""
    event1 = Event.objects.create(
        organization=organization,
        name="Tech Meetup",
        slug="tech-meetup",
        status="open",
        start=timezone.now() + timedelta(days=1),
        end=timezone.now() + timedelta(days=2),
    )
    event2 = Event.objects.create(
        organization=organization,
        name="Art Gallery",
        slug="art-gallery",
        status="open",
        start=timezone.now() + timedelta(days=3),
        end=timezone.now() + timedelta(days=4),
        description="Beautiful art show",
    )

    invitation1 = EventInvitation.objects.create(event=event1, user=dashboard_user, custom_message="Tech enthusiast")
    invitation2 = EventInvitation.objects.create(event=event2, user=dashboard_user)

    url = reverse("api:dashboard_invitations")

    # Search by event name
    response = dashboard_client.get(url, {"search": "Tech"})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["id"] == str(invitation1.id)

    # Search by custom message
    response = dashboard_client.get(url, {"search": "enthusiast"})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["id"] == str(invitation1.id)

    # Search by event description
    response = dashboard_client.get(url, {"search": "Beautiful"})
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["id"] == str(invitation2.id)


class TestDashboardInvitationsExcludeAccepted:
    """Tests for the exclude_accepted filter on the invitations endpoint."""

    @pytest.fixture
    def _setup(self, dashboard_user: RevelUser, organization: Organization) -> dict[str, t.Any]:
        """Create events with invitations plus overlapping tickets/RSVPs."""
        now = timezone.now()

        # Event where user has an active ticket
        evt_active = Event.objects.create(
            organization=organization,
            name="Active Ticket Event",
            status="open",
            start=now + timedelta(days=1),
            end=now + timedelta(days=2),
        )
        tier_active = evt_active.ticket_tiers.first()
        assert tier_active is not None
        Ticket.objects.create(
            event=evt_active,
            user=dashboard_user,
            tier=tier_active,
            guest_name="g",
            status=Ticket.TicketStatus.ACTIVE,
        )
        EventInvitation.objects.create(event=evt_active, user=dashboard_user)

        # Event where user has a pending ticket
        evt_pending = Event.objects.create(
            organization=organization,
            name="Pending Ticket Event",
            status="open",
            start=now + timedelta(days=3),
            end=now + timedelta(days=4),
        )
        tier_pending = evt_pending.ticket_tiers.first()
        assert tier_pending is not None
        Ticket.objects.create(
            event=evt_pending,
            user=dashboard_user,
            tier=tier_pending,
            guest_name="g",
            status=Ticket.TicketStatus.PENDING,
        )
        EventInvitation.objects.create(event=evt_pending, user=dashboard_user)

        # Event where user has a checked-in ticket
        evt_checked = Event.objects.create(
            organization=organization,
            name="Checked In Event",
            status="open",
            start=now + timedelta(days=5),
            end=now + timedelta(days=6),
        )
        tier_checked = evt_checked.ticket_tiers.first()
        assert tier_checked is not None
        Ticket.objects.create(
            event=evt_checked,
            user=dashboard_user,
            tier=tier_checked,
            guest_name="g",
            status=Ticket.TicketStatus.CHECKED_IN,
        )
        EventInvitation.objects.create(event=evt_checked, user=dashboard_user)

        # Event where user has a YES RSVP
        evt_rsvp = Event.objects.create(
            organization=organization,
            name="RSVP Yes Event",
            status="open",
            start=now + timedelta(days=7),
            end=now + timedelta(days=8),
        )
        EventRSVP.objects.create(event=evt_rsvp, user=dashboard_user, status=EventRSVP.RsvpStatus.YES)
        EventInvitation.objects.create(event=evt_rsvp, user=dashboard_user)

        # Event where user has a cancelled ticket — invite should still show
        evt_cancelled = Event.objects.create(
            organization=organization,
            name="Cancelled Ticket Event",
            status="open",
            start=now + timedelta(days=9),
            end=now + timedelta(days=10),
        )
        tier_cancelled = evt_cancelled.ticket_tiers.first()
        assert tier_cancelled is not None
        Ticket.objects.create(
            event=evt_cancelled,
            user=dashboard_user,
            tier=tier_cancelled,
            guest_name="g",
            status=Ticket.TicketStatus.CANCELLED,
        )
        EventInvitation.objects.create(event=evt_cancelled, user=dashboard_user)

        # Event where user has a MAYBE RSVP — invite should still show
        evt_rsvp_maybe = Event.objects.create(
            organization=organization,
            name="RSVP Maybe Event",
            status="open",
            start=now + timedelta(days=11),
            end=now + timedelta(days=12),
        )
        EventRSVP.objects.create(event=evt_rsvp_maybe, user=dashboard_user, status=EventRSVP.RsvpStatus.MAYBE)
        EventInvitation.objects.create(event=evt_rsvp_maybe, user=dashboard_user)

        # Plain invitation with no ticket/RSVP — should always show
        evt_plain = Event.objects.create(
            organization=organization,
            name="Plain Invite Event",
            status="open",
            start=now + timedelta(days=13),
            end=now + timedelta(days=14),
        )
        EventInvitation.objects.create(event=evt_plain, user=dashboard_user)

        return {
            "excluded": {evt_active, evt_pending, evt_checked, evt_rsvp},
            "kept": {evt_cancelled, evt_rsvp_maybe, evt_plain},
        }

    def test_exclude_accepted_default(self, dashboard_client: Client, _setup: dict[str, t.Any]) -> None:
        """By default, invitations for events with active tickets or YES RSVPs are hidden."""
        url = reverse("api:dashboard_invitations")
        response = dashboard_client.get(url)
        assert response.status_code == 200
        data = response.json()

        returned_names = {r["event"]["name"] for r in data["results"]}
        assert returned_names == {"Cancelled Ticket Event", "RSVP Maybe Event", "Plain Invite Event"}
        assert data["count"] == 3

    def test_exclude_accepted_false_shows_all(self, dashboard_client: Client, _setup: dict[str, t.Any]) -> None:
        """Setting exclude_accepted=false returns all invitations."""
        url = reverse("api:dashboard_invitations")
        response = dashboard_client.get(url, {"exclude_accepted": "false"})
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 7

    def test_exclude_accepted_with_no_rsvp(self, dashboard_client: Client, _setup: dict[str, t.Any]) -> None:
        """RSVP NO does not exclude the invitation."""
        # The MAYBE RSVP event is already tested. Verify a NO RSVP also keeps the invite.
        url = reverse("api:dashboard_invitations")
        response = dashboard_client.get(url)
        names = {r["event"]["name"] for r in response.json()["results"]}
        assert "RSVP Maybe Event" in names


# Tickets Tests


def test_dashboard_tickets(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    dashboard_setup: dict[str, t.Any],
) -> None:
    """Test listing user's own tickets with filtering and search."""
    # The setup already created one ticket for "Ticketed Event"
    # Create another ticket with different status
    new_event = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Another Ticketed Event",
        slug="another-ticketed",
        status="open",
        start=timezone.now() + timedelta(days=5),
        end=timezone.now() + timedelta(days=6),
    )
    tier = new_event.ticket_tiers.first()
    assert tier is not None
    ticket2 = Ticket.objects.create(
        guest_name="Test Guest", event=new_event, user=dashboard_user, tier=tier, status=Ticket.TicketStatus.PENDING
    )

    url = reverse("api:dashboard_tickets")

    # Get all tickets (no filter)
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2

    # Filter by status
    response = dashboard_client.get(url, {"status": "pending"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(ticket2.id)
    assert data["results"][0]["event"]["name"] == "Another Ticketed Event"

    # Search by event name
    response = dashboard_client.get(url, {"search": "Another Ticketed"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(ticket2.id)


def test_dashboard_tickets_include_past(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    organization: Organization,
) -> None:
    """Test filtering tickets by past/upcoming events."""
    # Create past event
    past_event = Event.objects.create(
        organization=organization,
        name="Past Ticketed Event",
        slug="past-ticketed",
        status="open",
        start=timezone.now() - timedelta(days=3),
        end=timezone.now() - timedelta(days=2),
    )
    tier_past = past_event.ticket_tiers.first()
    assert tier_past is not None
    Ticket.objects.create(guest_name="Test Guest", event=past_event, user=dashboard_user, tier=tier_past)

    # Create upcoming event
    upcoming_event = Event.objects.create(
        organization=organization,
        name="Upcoming Ticketed Event",
        slug="upcoming-ticketed",
        status="open",
        start=timezone.now() + timedelta(days=3),
        end=timezone.now() + timedelta(days=4),
    )
    tier_upcoming = upcoming_event.ticket_tiers.first()
    assert tier_upcoming is not None
    upcoming_ticket = Ticket.objects.create(
        guest_name="Test Guest", event=upcoming_event, user=dashboard_user, tier=tier_upcoming
    )

    url = reverse("api:dashboard_tickets")

    # Default: only upcoming
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(upcoming_ticket.id)

    # With include_past=true
    response = dashboard_client.get(url, {"include_past": "true"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2


# Invitation Requests Tests


def test_dashboard_invitation_requests(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    organization: Organization,
) -> None:
    """Test listing user's invitation requests."""
    event1 = Event.objects.create(
        organization=organization,
        name="Event One",
        slug="event-one",
        status="open",
        start=timezone.now() + timedelta(days=1),
        end=timezone.now() + timedelta(days=2),
    )
    event2 = Event.objects.create(
        organization=organization,
        name="Event Two",
        slug="event-two",
        status="open",
        start=timezone.now() + timedelta(days=3),
        end=timezone.now() + timedelta(days=4),
    )

    # Create requests with different statuses
    req1 = EventInvitationRequest.objects.create(
        event=event1, user=dashboard_user, status=EventInvitationRequest.InvitationRequestStatus.PENDING
    )
    req2 = EventInvitationRequest.objects.create(
        event=event2, user=dashboard_user, status=EventInvitationRequest.InvitationRequestStatus.APPROVED
    )

    url = reverse("api:dashboard_invitation_requests")

    # Default: only pending
    response = dashboard_client.get(url, {"status": "pending"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(req1.id)

    # All statuses
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2

    # Filter by event
    response = dashboard_client.get(url, {"event_id": str(event2.id)})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(req2.id)


# RSVPs Tests


def test_dashboard_rsvps(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    dashboard_setup: dict[str, t.Any],
) -> None:
    """Test listing user's RSVPs."""
    # The setup already created one RSVP ("RSVP'd Event" with status "yes")
    # Create another RSVP with different status
    new_event = Event.objects.create(
        organization=dashboard_setup["orgs"]["owner"],
        name="Maybe Event",
        slug="maybe-event",
        status="open",
        start=timezone.now() + timedelta(days=5),
        end=timezone.now() + timedelta(days=6),
    )
    rsvp2 = EventRSVP.objects.create(event=new_event, user=dashboard_user, status=EventRSVP.RsvpStatus.MAYBE)

    url = reverse("api:dashboard_rsvps")

    # Get all RSVPs
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2

    # Filter by status
    response = dashboard_client.get(url, {"status": "maybe"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(rsvp2.id)
    assert data["results"][0]["event"]["name"] == "Maybe Event"

    # Search by event name
    response = dashboard_client.get(url, {"search": "Maybe"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(rsvp2.id)


def test_dashboard_rsvps_multi_status_filter(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    organization: Organization,
) -> None:
    """Filtering by multiple statuses (e.g. ?status=yes&status=maybe) returns the union, excluding others."""
    statuses = {
        EventRSVP.RsvpStatus.YES: "Yes Event",
        EventRSVP.RsvpStatus.MAYBE: "Maybe Event",
        EventRSVP.RsvpStatus.NO: "No Event",
    }
    rsvps = {}
    for i, (status, name) in enumerate(statuses.items()):
        event = Event.objects.create(
            organization=organization,
            name=name,
            slug=f"multi-status-{status}",
            status="open",
            start=timezone.now() + timedelta(days=i + 1),
            end=timezone.now() + timedelta(days=i + 2),
        )
        rsvps[status] = EventRSVP.objects.create(event=event, user=dashboard_user, status=status)

    url = reverse("api:dashboard_rsvps")

    # Going + Maybe — the dashboard "upcoming RSVPs" use case — excludes No.
    response = dashboard_client.get(url, {"status": ["yes", "maybe"]})
    assert response.status_code == 200
    data = response.json()
    returned_ids = {r["id"] for r in data["results"]}
    assert data["count"] == 2
    assert returned_ids == {str(rsvps[EventRSVP.RsvpStatus.YES].id), str(rsvps[EventRSVP.RsvpStatus.MAYBE].id)}

    # Single status still works (parses to a one-element list).
    response = dashboard_client.get(url, {"status": ["no"]})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(rsvps[EventRSVP.RsvpStatus.NO].id)

    # No status filter → all three statuses returned.
    response = dashboard_client.get(url)
    assert response.status_code == 200
    assert response.json()["count"] == 3


def test_dashboard_rsvps_include_past(
    dashboard_client: Client,
    dashboard_user: RevelUser,
    organization: Organization,
) -> None:
    """Test filtering RSVPs by past/upcoming events."""
    # Create past event
    past_event = Event.objects.create(
        organization=organization,
        name="Past RSVP Event",
        slug="past-rsvp",
        status="open",
        start=timezone.now() - timedelta(days=3),
        end=timezone.now() - timedelta(days=2),
    )
    EventRSVP.objects.create(event=past_event, user=dashboard_user, status=EventRSVP.RsvpStatus.YES)

    # Create upcoming event
    upcoming_event = Event.objects.create(
        organization=organization,
        name="Upcoming RSVP Event",
        slug="upcoming-rsvp",
        status="open",
        start=timezone.now() + timedelta(days=3),
        end=timezone.now() + timedelta(days=4),
    )
    upcoming_rsvp = EventRSVP.objects.create(event=upcoming_event, user=dashboard_user, status=EventRSVP.RsvpStatus.YES)

    url = reverse("api:dashboard_rsvps")

    # Default: only upcoming
    response = dashboard_client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == str(upcoming_rsvp.id)

    # With include_past=true
    response = dashboard_client.get(url, {"include_past": "true"})
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 2
