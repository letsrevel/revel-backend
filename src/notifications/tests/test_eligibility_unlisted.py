"""Address visibility in notifications, with UNLISTED events and ticket or RSVP holders.

``BatchParticipationChecker.can_see_address`` must give the same answer as the model.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventRSVP,
    Organization,
    Ticket,
    TicketTier,
)
from events.models.mixins import ResourceVisibility
from notifications.service.eligibility import (
    BatchParticipationChecker,
)


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="owner", email="owner@test.com", password="pass")


@pytest.fixture
def ticket_user(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="ticket", email="ticket@test.com", password="pass")


@pytest.fixture
def rsvp_user(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="rsvp", email="rsvp@test.com", password="pass")


@pytest.fixture
def random_user(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="random", email="random@test.com", password="pass")


@pytest.fixture
def organization(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Test Org", slug="test-org-elig", owner=owner)


@pytest.fixture
def unlisted_event(organization: Organization) -> Event:
    next_week = timezone.now() + timedelta(days=7)
    return Event.objects.create(
        organization=organization,
        name="Unlisted Event",
        slug="unlisted-event-elig",
        visibility=Event.Visibility.UNLISTED,
        event_type=Event.EventType.PUBLIC,
        status=Event.EventStatus.OPEN,
        start=next_week,
        end=next_week + timedelta(hours=2),
        requires_ticket=True,
    )


@pytest.fixture
def ticket_tier(unlisted_event: Event) -> TicketTier:
    return TicketTier.objects.get(event=unlisted_event, name="General Admission")


pytestmark = pytest.mark.django_db


class TestUnlistedAddressVisibilityBatchParity:
    """BatchParticipationChecker.can_see_address handles UNLISTED like PUBLIC."""

    def test_unlisted_address_visible_to_random_user(self, unlisted_event: Event, random_user: RevelUser) -> None:
        unlisted_event.visibility_settings = {"address_visibility": ResourceVisibility.UNLISTED}
        unlisted_event.save()

        checker = BatchParticipationChecker(unlisted_event)
        assert checker.can_see_address(random_user.id) is True
        assert unlisted_event.can_user_see_address(random_user) is True


class TestAddressVisibilityTicketAndRsvpParity:
    """can_see_address matches Event.can_user_see_address for non-active tickets and MAYBE RSVPs."""

    def _assert_parity(self, event: Event, user: RevelUser, expected: bool) -> None:
        checker = BatchParticipationChecker(event)
        assert checker.can_see_address(user.id) is expected
        assert event.can_user_see_address(user) is expected

    @pytest.mark.parametrize("visibility", [ResourceVisibility.ATTENDEES_ONLY, ResourceVisibility.PRIVATE])
    def test_checked_in_ticket_holder_can_see(
        self, unlisted_event: Event, ticket_tier: TicketTier, ticket_user: RevelUser, visibility: str
    ) -> None:
        Ticket.objects.create(
            event=unlisted_event,
            user=ticket_user,
            tier=ticket_tier,
            guest_name="Checked In",
            status=Ticket.TicketStatus.CHECKED_IN,
        )
        unlisted_event.visibility_settings = {"address_visibility": visibility}
        unlisted_event.save()

        self._assert_parity(unlisted_event, ticket_user, True)

    def test_pending_online_ticket_holder_cannot_see(
        self, unlisted_event: Event, ticket_tier: TicketTier, ticket_user: RevelUser
    ) -> None:
        ticket_tier.payment_method = TicketTier.PaymentMethod.ONLINE
        ticket_tier.save()
        Ticket.objects.create(
            event=unlisted_event,
            user=ticket_user,
            tier=ticket_tier,
            guest_name="Pending",
            status=Ticket.TicketStatus.PENDING,
        )
        unlisted_event.visibility_settings = {"address_visibility": ResourceVisibility.ATTENDEES_ONLY}
        unlisted_event.save()

        self._assert_parity(unlisted_event, ticket_user, False)

    def test_cancelled_ticket_holder_cannot_see(
        self, unlisted_event: Event, ticket_tier: TicketTier, ticket_user: RevelUser
    ) -> None:
        Ticket.objects.create(
            event=unlisted_event,
            user=ticket_user,
            tier=ticket_tier,
            guest_name="Cancelled",
            status=Ticket.TicketStatus.CANCELLED,
        )
        unlisted_event.visibility_settings = {"address_visibility": ResourceVisibility.ATTENDEES_ONLY}
        unlisted_event.save()

        self._assert_parity(unlisted_event, ticket_user, False)

    def test_private_maybe_rsvp_without_invitation_cannot_see(
        self, unlisted_event: Event, rsvp_user: RevelUser
    ) -> None:
        EventRSVP.objects.create(event=unlisted_event, user=rsvp_user, status=EventRSVP.RsvpStatus.MAYBE)
        unlisted_event.visibility_settings = {"address_visibility": ResourceVisibility.PRIVATE}
        unlisted_event.save()

        self._assert_parity(unlisted_event, rsvp_user, False)
