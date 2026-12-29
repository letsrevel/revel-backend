"""Tests for BatchTicketService._assert_purchasable_by via create_batch.

Validates the purchasability enforcement logic that controls who can buy
tickets from a tier based on the tier's `purchasable_by` setting and
`restrict_purchase_to_linked_invitations` flag.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitation,
    Organization,
    OrganizationMember,
    TicketTier,
)
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService

pytestmark = pytest.mark.django_db

# Shorthand alias used throughout the test class
PB = TicketTier.PurchasableBy


class TestPurchasableByInvited:
    """INVITED tier -- only users with an EventInvitation can purchase."""

    @pytest.fixture
    def event(self, organization: Organization) -> Event:
        """An open event with a future start date."""
        return Event.objects.create(
            organization=organization,
            name="Invited Tier Event",
            slug="invited-tier-event",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            start=timezone.now() + timedelta(days=7),
            status=Event.EventStatus.OPEN,
            max_tickets_per_user=10,
        )

    @pytest.fixture
    def invited_tier(self, event: Event) -> TicketTier:
        """A free INVITED tier with restrict_purchase_to_linked_invitations=False."""
        return TicketTier.objects.create(
            event=event,
            name="Invitee GA",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=False,
        )

    @pytest.fixture
    def restricted_tier(self, event: Event) -> TicketTier:
        """A free INVITED tier with restrict_purchase_to_linked_invitations=True."""
        return TicketTier.objects.create(
            event=event,
            name="VIP Invitee",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=True,
        )

    def test_uninvited_user_blocked_from_invited_tier(
        self,
        event: Event,
        invited_tier: TicketTier,
        public_user: RevelUser,
    ) -> None:
        """A user without an invitation is blocked from an INVITED tier.

        Even with restrict_purchase_to_linked_invitations=False, the user
        must have an EventInvitation record for the event.
        """
        # Arrange -- no invitation created for public_user
        service = BatchTicketService(event, invited_tier, public_user)
        items = [TicketPurchaseItem(guest_name="Uninvited")]

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            service.create_batch(items)
        assert exc_info.value.status_code == 403


class TestPurchasableByInvitedAndMembers:
    """INVITED_AND_MEMBERS tier -- members OR invited users can purchase."""

    @pytest.fixture
    def event(self, organization: Organization) -> Event:
        """An open event with a future start date."""
        return Event.objects.create(
            organization=organization,
            name="Invited-Members Event",
            slug="invited-members-event",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            start=timezone.now() + timedelta(days=7),
            status=Event.EventStatus.OPEN,
            max_tickets_per_user=10,
        )

    @pytest.fixture
    def unrestricted_tier(self, event: Event) -> TicketTier:
        """INVITED_AND_MEMBERS tier without tier-linked restriction."""
        return TicketTier.objects.create(
            event=event,
            name="Combined GA",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED_AND_MEMBERS,
            restrict_purchase_to_linked_invitations=False,
        )

    @pytest.fixture
    def restricted_tier(self, event: Event) -> TicketTier:
        """INVITED_AND_MEMBERS tier with tier-linked restriction."""
        return TicketTier.objects.create(
            event=event,
            name="Combined VIP",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED_AND_MEMBERS,
            restrict_purchase_to_linked_invitations=True,
        )

    def test_invited_user_can_purchase_unrestricted_tier(
        self,
        event: Event,
        unrestricted_tier: TicketTier,
        public_user: RevelUser,
    ) -> None:
        """An invited non-member can purchase from INVITED_AND_MEMBERS tier (restrict=False)."""
        # Arrange
        EventInvitation.objects.create(event=event, user=public_user)
        service = BatchTicketService(event, unrestricted_tier, public_user)
        items = [TicketPurchaseItem(guest_name="Invited")]

        # Act
        result = service.create_batch(items)

        # Assert
        assert isinstance(result, list)
        assert len(result) == 1

    def test_uninvited_non_member_blocked(
        self,
        event: Event,
        unrestricted_tier: TicketTier,
        public_user: RevelUser,
    ) -> None:
        """A user who is neither a member nor invited is blocked."""
        # Arrange
        service = BatchTicketService(event, unrestricted_tier, public_user)
        items = [TicketPurchaseItem(guest_name="Nobody")]

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            service.create_batch(items)
        assert exc_info.value.status_code == 403


class TestPurchasableByEdgeCases:
    """Edge cases and cross-cutting scenarios for purchasability enforcement."""

    @pytest.fixture
    def event(self, organization: Organization) -> Event:
        """An open event with a future start date."""
        return Event.objects.create(
            organization=organization,
            name="Edge Case Event",
            slug="edge-case-event",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            start=timezone.now() + timedelta(days=7),
            status=Event.EventStatus.OPEN,
            max_tickets_per_user=10,
        )

    def test_invitation_linked_to_different_tier_does_not_grant_access(
        self,
        event: Event,
        public_user: RevelUser,
    ) -> None:
        """An invitation linked to tier A does not grant access to restricted tier B.

        When restrict_purchase_to_linked_invitations is True, the invitation
        must specifically link to the exact tier being purchased.
        """
        # Arrange
        tier_a = TicketTier.objects.create(
            event=event,
            name="Tier A",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=True,
        )
        tier_b = TicketTier.objects.create(
            event=event,
            name="Tier B",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=True,
        )
        invitation = EventInvitation.objects.create(event=event, user=public_user)
        invitation.tiers.add(tier_a)  # linked to A, not B

        service = BatchTicketService(event, tier_b, public_user)
        items = [TicketPurchaseItem(guest_name="Wrong Tier")]

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            service.create_batch(items)
        assert exc_info.value.status_code == 403

    def test_invitation_linked_to_multiple_tiers_grants_access_to_each(
        self,
        event: Event,
        public_user: RevelUser,
    ) -> None:
        """An invitation linked to multiple tiers grants access to each of them.

        When the invitation's tiers M2M includes both tier A and tier B,
        the user can purchase from either one.
        """
        # Arrange
        tier_a = TicketTier.objects.create(
            event=event,
            name="Multi-Tier A",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=True,
        )
        tier_b = TicketTier.objects.create(
            event=event,
            name="Multi-Tier B",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.INVITED,
            restrict_purchase_to_linked_invitations=True,
        )
        invitation = EventInvitation.objects.create(event=event, user=public_user)
        invitation.tiers.add(tier_a, tier_b)

        # Act & Assert -- both tiers should succeed
        service_a = BatchTicketService(event, tier_a, public_user)
        result_a = service_a.create_batch([TicketPurchaseItem(guest_name="From A")])
        assert isinstance(result_a, list)

        service_b = BatchTicketService(event, tier_b, public_user)
        result_b = service_b.create_batch([TicketPurchaseItem(guest_name="From B")])
        assert isinstance(result_b, list)

    def test_banned_member_blocked_from_members_tier(
        self,
        event: Event,
        member_user: RevelUser,
        organization: Organization,
    ) -> None:
        """A banned member is not considered active and is blocked from MEMBERS tier.

        The active_only() manager filter only returns ACTIVE memberships.
        """
        # Arrange
        OrganizationMember.objects.create(
            organization=organization,
            user=member_user,
            status=OrganizationMember.MembershipStatus.BANNED,
        )
        tier = TicketTier.objects.create(
            event=event,
            name="Members Only",
            price=Decimal("0"),
            payment_method=TicketTier.PaymentMethod.FREE,
            purchasable_by=PB.MEMBERS,
        )
        service = BatchTicketService(event, tier, member_user)
        items = [TicketPurchaseItem(guest_name="Banned")]

        # Act & Assert
        with pytest.raises(HttpError) as exc_info:
            service.create_batch(items)
        assert exc_info.value.status_code == 403
