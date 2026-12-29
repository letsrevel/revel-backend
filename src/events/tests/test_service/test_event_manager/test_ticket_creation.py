"""Tests for eligibility checks and membership tier restrictions."""

import typing as t

import pytest

from accounts.models import RevelUser
from events.models import (
    Event,
    MembershipTier,
    OrganizationMember,
    TicketTier,
)
from events.service.event_manager import EventManager
from events.service.tier_eligibility import get_eligible_tiers

pytestmark = pytest.mark.django_db


# --- Test Cases for Eligibility Checks ---


def test_bypass_eligibility_allows_ineligible_user(public_user: RevelUser, members_only_event: Event) -> None:
    """Verify that bypass=True makes an ineligible user pass eligibility check."""
    handler = EventManager(user=public_user, event=members_only_event)

    eligibility = handler.check_eligibility(bypass=True)

    assert eligibility.allowed is True


# --- Test Cases for Membership Tier Restrictions via get_eligible_tiers ---


def test_ticket_tier_with_membership_restriction_allows_correct_tier(
    member_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """User with required membership tier can see restricted ticket tier."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")
    OrganizationMember.objects.create(
        organization=organization, user=member_user, tier=gold_tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="VIP Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier)

    eligible = get_eligible_tiers(public_event, member_user)

    assert ticket_tier in eligible


def test_ticket_tier_with_membership_restriction_blocks_wrong_tier(
    member_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """User with wrong membership tier cannot see restricted ticket tier."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")
    silver_tier = MembershipTier.objects.create(organization=organization, name="Silver")

    OrganizationMember.objects.create(
        organization=organization,
        user=member_user,
        tier=silver_tier,
        status=OrganizationMember.MembershipStatus.ACTIVE,
    )

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="VIP Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier)

    eligible = get_eligible_tiers(public_event, member_user)

    assert ticket_tier not in eligible


def test_ticket_tier_with_membership_restriction_blocks_non_member(
    public_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """Non-member cannot see membership-restricted ticket tier."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="VIP Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier)

    eligible = get_eligible_tiers(public_event, public_user)

    assert ticket_tier not in eligible


def test_ticket_tier_with_membership_restriction_allows_multiple_tiers(
    member_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """Ticket tier restricted to multiple membership tiers allows any of them."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")
    platinum_tier = MembershipTier.objects.create(organization=organization, name="Platinum")
    silver_tier = MembershipTier.objects.create(organization=organization, name="Silver")

    OrganizationMember.objects.create(
        organization=organization,
        user=member_user,
        tier=silver_tier,
        status=OrganizationMember.MembershipStatus.ACTIVE,
    )

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="Premium Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier, platinum_tier, silver_tier)

    eligible = get_eligible_tiers(public_event, member_user)

    assert ticket_tier in eligible


def test_ticket_tier_with_membership_restriction_blocks_inactive_member(
    member_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """User with paused membership cannot see tier-restricted ticket."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")

    OrganizationMember.objects.create(
        organization=organization,
        user=member_user,
        tier=gold_tier,
        status=OrganizationMember.MembershipStatus.PAUSED,
    )

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="VIP Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier)

    eligible = get_eligible_tiers(public_event, member_user)

    assert ticket_tier not in eligible


def test_ticket_tier_with_membership_restriction_blocks_member_without_tier(
    member_user: RevelUser, public_event: Event, organization: t.Any
) -> None:
    """Member without any tier cannot see tier-restricted ticket."""
    gold_tier = MembershipTier.objects.create(organization=organization, name="Gold")

    OrganizationMember.objects.create(
        organization=organization, user=member_user, tier=None, status=OrganizationMember.MembershipStatus.ACTIVE
    )

    ticket_tier = TicketTier.objects.create(
        event=public_event, name="VIP Ticket", payment_method=TicketTier.PaymentMethod.FREE
    )
    ticket_tier.restricted_to_membership_tiers.add(gold_tier)

    eligible = get_eligible_tiers(public_event, member_user)

    assert ticket_tier not in eligible


@pytest.mark.parametrize(
    "status,sees_visible_tier",
    [
        (OrganizationMember.MembershipStatus.PAUSED, True),
        (OrganizationMember.MembershipStatus.CANCELLED, False),
        (OrganizationMember.MembershipStatus.BANNED, False),
    ],
)
def test_non_active_member_tier_access(
    member_user: RevelUser,
    public_event: Event,
    organization: t.Any,
    status: OrganizationMember.MembershipStatus,
    sees_visible_tier: bool,
) -> None:
    """PAUSED sees a MEMBERS_ONLY tier; none buy a MEMBERS tier; CANCELLED and BANNED see neither."""
    OrganizationMember.objects.create(organization=organization, user=member_user, status=status)
    visible_tier = TicketTier.objects.create(
        event=public_event,
        name="Members-visible",
        payment_method=TicketTier.PaymentMethod.FREE,
        visibility=TicketTier.Visibility.MEMBERS_ONLY,
        purchasable_by=TicketTier.PurchasableBy.PUBLIC,
    )
    member_purchase_tier = TicketTier.objects.create(
        event=public_event,
        name="Members-purchase",
        payment_method=TicketTier.PaymentMethod.FREE,
        visibility=TicketTier.Visibility.PUBLIC,
        purchasable_by=TicketTier.PurchasableBy.MEMBERS,
    )

    eligible = get_eligible_tiers(public_event, member_user)

    assert (visible_tier in eligible) is sees_visible_tier
    assert member_purchase_tier not in eligible
