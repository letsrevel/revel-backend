"""The audience of an event notification, and the shape of the query that finds it (#2052)."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitation,
    EventRSVP,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    Ticket,
    TicketTier,
)
from notifications.enums import NotificationType
from notifications.models import NotificationPreference
from notifications.service.eligibility import (
    _event_notification_candidates,
    get_eligible_users_for_event_notification,
)

pytestmark = pytest.mark.django_db

# Staff and owner are in every audience. "multi" is staff, so it is too.
STAFF = {"owner", "staff", "multi"}
MEMBERS = {"active_member", "paused_member"}
# Explicit participation. "silenced" has a ticket too, but is never in an audience.
EXPLICIT = {"rsvp_yes", "rsvp_maybe", "ticket_pending", "ticket_active", "ticket_checked_in", "invited", "no_prefs"}
# A candidate that the Python filter drops: a PENDING ticket on an ONLINE tier.
ONLINE_PENDING = {"ticket_pending_online"}


@pytest.fixture
def people(
    django_user_model: type[RevelUser],
    organization: Organization,
    event: Event,
    owner: RevelUser,
    offline_tier: TicketTier,
    online_tier: TicketTier,
) -> dict[str, RevelUser]:
    """One person for each way of being (or not being) in an audience."""
    names = [
        "staff",
        "active_member",
        "paused_member",
        "cancelled_member",
        "rsvp_yes",
        "rsvp_maybe",
        "rsvp_no",
        "ticket_pending",
        "ticket_pending_online",
        "ticket_active",
        "ticket_checked_in",
        "ticket_cancelled",
        "invited",
        "silenced",
        "no_prefs",
        "multi",
        "outsider",
        "other_event",
    ]
    users = {
        name: django_user_model.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com")
        for name in names
    }
    users["owner"] = owner

    def ticket(name: str, status: Ticket.TicketStatus, tier: TicketTier = offline_tier) -> None:
        Ticket.objects.create(event=tier.event, user=users[name], tier=tier, status=status, guest_name=name)

    def rsvp(name: str, status: EventRSVP.RsvpStatus) -> None:
        EventRSVP.objects.create(event=event, user=users[name], status=status)

    for name in ["staff", "multi"]:
        OrganizationStaff.objects.create(organization=organization, user=users[name])
    for name, status in [
        ("active_member", OrganizationMember.MembershipStatus.ACTIVE),
        ("paused_member", OrganizationMember.MembershipStatus.PAUSED),
        ("cancelled_member", OrganizationMember.MembershipStatus.CANCELLED),
        ("multi", OrganizationMember.MembershipStatus.ACTIVE),
    ]:
        OrganizationMember.objects.create(organization=organization, user=users[name], status=status)

    rsvp("rsvp_yes", EventRSVP.RsvpStatus.YES)
    rsvp("rsvp_maybe", EventRSVP.RsvpStatus.MAYBE)
    rsvp("rsvp_no", EventRSVP.RsvpStatus.NO)
    rsvp("multi", EventRSVP.RsvpStatus.YES)

    ticket("ticket_pending", Ticket.TicketStatus.PENDING)
    ticket("ticket_pending_online", Ticket.TicketStatus.PENDING, online_tier)
    ticket("ticket_active", Ticket.TicketStatus.ACTIVE)
    ticket("ticket_checked_in", Ticket.TicketStatus.CHECKED_IN)
    ticket("ticket_cancelled", Ticket.TicketStatus.CANCELLED)
    ticket("silenced", Ticket.TicketStatus.ACTIVE)
    for _ in range(3):
        ticket("multi", Ticket.TicketStatus.ACTIVE)

    for name in ["invited", "no_prefs", "multi"]:
        EventInvitation.objects.create(event=event, user=users[name])

    # Participation in another event of the same organization does not count here.
    other = Event.objects.create(
        organization=organization, name="Other", slug="other", start=event.start, end=event.end
    )
    EventInvitation.objects.create(event=other, user=users["other_event"])
    EventRSVP.objects.create(event=other, user=users["other_event"], status=EventRSVP.RsvpStatus.YES)
    other_tier = TicketTier.objects.create(event=other, name="Other tier")
    ticket("other_event", Ticket.TicketStatus.ACTIVE, other_tier)

    # Staff, owner and members of another organization are in no audience of this event.
    for name in ["foreign_owner", "foreign_staff", "foreign_member"]:
        users[name] = django_user_model.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com")
    foreign = Organization.objects.create(name="Foreign", slug="foreign", owner=users["foreign_owner"])
    OrganizationStaff.objects.create(organization=foreign, user=users["foreign_staff"])
    OrganizationMember.objects.create(organization=foreign, user=users["foreign_member"])

    NotificationPreference.objects.filter(user=users["silenced"]).update(silence_all_notifications=True)
    NotificationPreference.objects.filter(user=users["no_prefs"]).delete()
    return users


@pytest.mark.parametrize("notification_type", [NotificationType.EVENT_OPEN, NotificationType.EVENT_UPDATED])
@pytest.mark.parametrize("visibility", list(Event.Visibility))
def test_audience_per_visibility(
    visibility: Event.Visibility,
    notification_type: NotificationType,
    event: Event,
    people: dict[str, RevelUser],
) -> None:
    """The candidates and the final audience hold exactly the expected people, each once."""
    Event.objects.filter(pk=event.pk).update(visibility=visibility)
    event.refresh_from_db()
    event_open = notification_type == NotificationType.EVENT_OPEN

    explicit: set[str] = set()
    members: set[str] = set()
    if visibility != Event.Visibility.STAFF_ONLY:
        explicit = EXPLICIT | ONLINE_PENDING
    if visibility == Event.Visibility.MEMBERS_ONLY or (visibility == Event.Visibility.PUBLIC and event_open):
        members = MEMBERS
    expected_candidates = STAFF | explicit | members
    # The Python filter counts members only for EVENT_OPEN.
    expected_final = expected_candidates - ONLINE_PENDING - (set() if event_open else MEMBERS)

    candidates = [u.pk for u in _event_notification_candidates(event, notification_type)]
    final = [u.pk for u in get_eligible_users_for_event_notification(event, notification_type)]

    name_of = {user.pk: name for name, user in people.items()}
    assert sorted(name_of[pk] for pk in candidates) == sorted(expected_candidates)
    assert sorted(name_of[pk] for pk in final) == sorted(expected_final)


@pytest.mark.parametrize("visibility", list(Event.Visibility))
def test_candidate_query_does_not_multiply_rows(
    visibility: Event.Visibility, event: Event, people: dict[str, RevelUser]
) -> None:
    """Many RSVPs, tickets and invitations must not be joined into one row set."""
    event.visibility = visibility

    with CaptureQueriesContext(connection) as queries:
        get_eligible_users_for_event_notification(event, NotificationType.EVENT_OPEN)

    # The one select of candidates: it is the only user query that loads the preferences.
    [sql] = [
        q["sql"]
        for q in queries.captured_queries
        if 'FROM "accounts_reveluser"' in q["sql"] and '"notifications_notificationpreference"' in q["sql"]
    ]

    for table in [
        "events_organizationstaff",
        "events_organizationmember",
        "events_eventrsvp",
        "events_ticket",
        "events_eventinvitation",
    ]:
        assert f'JOIN "{table}"' not in sql
    assert 'JOIN "events_organization"' not in sql
    assert "SELECT DISTINCT" not in sql
