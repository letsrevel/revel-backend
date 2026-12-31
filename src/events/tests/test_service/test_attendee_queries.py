"""Who attends an event, and the shape of the queries that find them (#2053)."""

import re
import typing as t

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import DietaryPreference, RevelUser, UserDietaryPreference
from events.models import (
    AttendeeVisibilityFlag,
    Event,
    EventInvitation,
    EventRSVP,
    Organization,
    OrganizationStaff,
    Ticket,
    TicketTier,
)
from events.models.ticket import TicketSaleSource
from events.schema import AttendeeSchema
from events.service import event_service
from events.service.attendee_list import get_event_attendee_list
from events.service.pronouns import get_event_pronoun_distribution
from events.tasks.attendees import build_attendee_visibility_flags

pytestmark = pytest.mark.django_db

# Box-office ticket and staff RSVP: they attend, but their profile is not the organization's to show.
STAFF_ORIGINATED = {"box_office", "staff_rsvp"}
KNOWN = {"active", "checked_in", "rsvp_yes", "everything", "several"}
ATTENDEES = KNOWN | STAFF_ORIGINATED
VIEWERS = ATTENDEES | {"invited"}
# A join from a user id to one of these multiplies rows. Inside a subquery Django aliases both tables.
MULTIPLYING_JOIN = re.compile(
    r'JOIN "(?:events_ticket|events_eventrsvp|events_eventinvitation)"(?: [A-Z]\d+)? '
    r'ON \((?:"accounts_reveluser"|[A-Z]\d+)\."id" = (?:"\w+"|[A-Z]\d+)\."user_id"'
)


@pytest.fixture
def people(django_user_model: type[RevelUser], event: Event) -> dict[str, RevelUser]:
    """One person for each way of being (or not being) an attendee of ``event``."""
    names = [*sorted(VIEWERS), "pending", "cancelled", "rsvp_maybe", "rsvp_no", "other_event"]
    preference = DietaryPreference.objects.get_or_create(name="Vegan")[0]
    users = {}
    for name in names:
        user = django_user_model.objects.create_user(
            username=f"{name}@example.com", email=f"{name}@example.com", pronouns=name
        )
        UserDietaryPreference.objects.create(user=user, preference=preference, comment=name, is_public=True)
        users[name] = user

    tier = TicketTier.objects.create(event=event, name="Attendee queries")

    def ticket(name: str, status: Ticket.TicketStatus, tier: TicketTier = tier, **extra: t.Any) -> None:
        Ticket.objects.create(event=tier.event, user=users[name], tier=tier, status=status, guest_name=name, **extra)

    def rsvp(name: str, status: EventRSVP.RsvpStatus, **extra: t.Any) -> None:
        EventRSVP.objects.create(event=event, user=users[name], status=status, **extra)

    ticket("active", Ticket.TicketStatus.ACTIVE)
    ticket("checked_in", Ticket.TicketStatus.CHECKED_IN)
    ticket("pending", Ticket.TicketStatus.PENDING)
    ticket("cancelled", Ticket.TicketStatus.CANCELLED)
    ticket("box_office", Ticket.TicketStatus.ACTIVE, sale_source=TicketSaleSource.BOX_OFFICE_COMP)
    rsvp("rsvp_yes", EventRSVP.RsvpStatus.YES)
    rsvp("rsvp_maybe", EventRSVP.RsvpStatus.MAYBE)
    rsvp("rsvp_no", EventRSVP.RsvpStatus.NO)
    rsvp("staff_rsvp", EventRSVP.RsvpStatus.YES, source=EventRSVP.Source.STAFF)
    for _ in range(3):
        ticket("several", Ticket.TicketStatus.ACTIVE)
        ticket("everything", Ticket.TicketStatus.ACTIVE)
    rsvp("everything", EventRSVP.RsvpStatus.YES)
    for name in ["invited", "everything"]:
        EventInvitation.objects.create(event=event, user=users[name])

    # Attendance of another event of the same organization does not count here.
    other = Event.objects.create(
        organization=event.organization, name="Other", slug="other", start=event.start, end=event.end
    )
    other_tier = TicketTier.objects.create(event=other, name="Other tier")
    ticket("other_event", Ticket.TicketStatus.ACTIVE, other_tier)
    EventRSVP.objects.create(event=other, user=users["other_event"], status=EventRSVP.RsvpStatus.YES)
    EventInvitation.objects.create(event=other, user=users["other_event"])
    return users


def _assert_no_row_multiplication(queries: CaptureQueriesContext, expected_unions: int) -> None:
    """The attendee selects are unions of user ids, with no join from the user table."""
    user_queries = [q["sql"] for q in queries.captured_queries if 'FROM "accounts_reveluser"' in q["sql"]]
    assert len([sql for sql in user_queries if " UNION " in sql]) == expected_unions
    assert not [sql for sql in user_queries if MULTIPLYING_JOIN.search(sql)]


def test_visibility_rebuild(event: Event, people: dict[str, RevelUser]) -> None:
    """The matrix holds each viewer against each attendee, and nobody else."""
    with CaptureQueriesContext(connection) as queries:
        build_attendee_visibility_flags(str(event.pk))

    name_of = {user.pk: name for name, user in people.items()}
    pairs = AttendeeVisibilityFlag.objects.filter(event=event).values_list("user_id", "target_id")
    assert sorted((name_of[v], name_of[a]) for v, a in pairs) == sorted((v, a) for v in VIEWERS for a in ATTENDEES)
    _assert_no_row_multiplication(queries, expected_unions=2)


def test_event_attendees(event: Event, people: dict[str, RevelUser], organization: Organization) -> None:
    """The owner gets every attendee once, in username order."""
    with CaptureQueriesContext(connection) as queries:
        usernames = [user.username for user in event.attendees(organization.owner)]

    assert usernames == sorted(f"{name}@example.com" for name in ATTENDEES)
    _assert_no_row_multiplication(queries, expected_unions=1)


def test_attendee_list(event: Event, people: dict[str, RevelUser], organization: Organization) -> None:
    """The staff list leaves out staff-originated accounts and counts each attendee once."""
    attendees = get_event_attendee_list(event, organization.owner)

    with CaptureQueriesContext(connection) as queries:
        usernames = [user.username for user in attendees]

    assert usernames == sorted(f"{name}@example.com" for name in KNOWN)
    assert attendees.all().count() == len(KNOWN)  # .all(): a real COUNT, not the result cache
    _assert_no_row_multiplication(queries, expected_unions=1)
    assert "SELECT DISTINCT" not in queries.captured_queries[0]["sql"]


def test_dietary_summary(event: Event, people: dict[str, RevelUser], organization: Organization) -> None:
    """Each known attendee contributes one preference."""
    with CaptureQueriesContext(connection) as queries:
        summary = event_service.get_event_dietary_summary(event, organization.owner)

    [preference] = summary.preferences
    assert sorted(preference.comments) == sorted(KNOWN)
    # One select for restrictions and one for preferences.
    _assert_no_row_multiplication(queries, expected_unions=2)


def test_pronoun_distribution(event: Event, people: dict[str, RevelUser], organization: Organization) -> None:
    """Each known attendee is counted once."""
    with CaptureQueriesContext(connection) as queries:
        result = get_event_pronoun_distribution(event, organization.owner)

    assert sorted((row.pronouns, row.count) for row in result.distribution) == sorted((name, 1) for name in KNOWN)
    assert result.total_attendees == len(KNOWN)
    _assert_no_row_multiplication(queries, expected_unions=1)


@pytest.mark.parametrize("attendee_count", [2, 10])
def test_attendee_list_roles_use_one_query(
    event: Event, organization: Organization, django_user_model: type[RevelUser], attendee_count: int
) -> None:
    """Roles come from the same select as the people, for any number of them."""
    tier = TicketTier.objects.create(event=event, name="Attendee roles")
    for index in range(attendee_count):
        email = f"role{index}@example.com"
        user = django_user_model.objects.create_user(username=email, email=email)
        OrganizationStaff.objects.create(organization=organization, user=user)
        Ticket.objects.create(event=event, user=user, tier=tier, status=Ticket.TicketStatus.ACTIVE, guest_name="Guest")
    attendees = get_event_attendee_list(event, organization.owner)

    with CaptureQueriesContext(connection) as queries:
        roles = [AttendeeSchema.from_orm(user).role for user in attendees]

    assert roles == [Organization.OrganizationRole.STAFF] * attendee_count
    assert len(queries) == 1
