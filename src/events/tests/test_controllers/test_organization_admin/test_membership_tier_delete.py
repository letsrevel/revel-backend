"""Tests for the membership-tier delete guard (#804).

Lives in its own module because ``test_members.py`` (tier CRUD) and
``test_subscriptions.py`` (plans/subscriptions) are both close to the
1000-line file limit.
"""

import re
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    Event,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
    TicketTier,
)
from events.models.mixins import ResourceVisibility
from events.service import organization_service
from events.service.subscription import lifecycle as subscription_lifecycle
from events.service.subscription import plans as subscription_plans

pytestmark = pytest.mark.django_db


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Probe Tier")


@pytest.fixture
def plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    return subscription_plans.create_plan(
        tier, name="Monthly", price=Decimal("10.00"), currency="EUR", period_unit="month"
    )


@pytest.fixture
def subscriber(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="tier_delete_subscriber", email="tier-delete-sub@example.com", password="pass"
    )


def _url(organization: Organization, tier: MembershipTier) -> str:
    return reverse("api:delete_membership_tier", kwargs={"slug": organization.slug, "tier_id": tier.id})


def test_delete_unreferenced_tier_returns_204(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier
) -> None:
    """A tier nothing references deletes cleanly."""
    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    assert not MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_unsubscribed_plan_returns_204(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
) -> None:
    """Plans nobody subscribed to cascade away with the tier."""
    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    assert not MembershipTier.objects.filter(id=tier.id).exists()
    assert not MembershipSubscriptionPlan.objects.filter(id=plan.id).exists()


def test_delete_tier_with_subscribed_plan_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
    subscriber: RevelUser,
) -> None:
    """A plan carrying a subscription PROTECTs the cascade — answer 409, not 500."""
    subscription_lifecycle.create_subscription(plan, subscriber)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert "subscriptions" in response.json()["detail"]
    assert MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_cancelled_subscription_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    plan: MembershipSubscriptionPlan,
    subscriber: RevelUser,
) -> None:
    """Terminal subscriptions are still money history: they keep blocking the delete (#804 repro)."""
    subscription = subscription_lifecycle.create_subscription(plan, subscriber)
    subscription_lifecycle.cancel_subscription(subscription, immediate=True)
    plan.refresh_from_db()

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert MembershipTier.objects.filter(id=tier.id).exists()


def test_delete_tier_with_membership_application_returns_409(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    subscriber: RevelUser,
) -> None:
    """Membership applications PROTECT their tier — answer 409, not 500."""
    OrganizationMembershipRequest.objects.create(organization=organization, user=subscriber, tier=tier)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    assert "applications" in response.json()["detail"]
    assert MembershipTier.objects.filter(id=tier.id).exists()


def _ticket_tier(event: Event, name: str, *restricted_to: MembershipTier, paused: bool = False) -> TicketTier:
    ticket_tier = TicketTier.objects.create(
        event=event, name=name, payment_method=TicketTier.PaymentMethod.FREE, sales_paused=paused
    )
    if restricted_to:
        ticket_tier.restricted_to_membership_tiers.set(restricted_to)
    return ticket_tier


def test_delete_pauses_ticket_tier_restricted_only_to_tier(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier restricted only to the deleted tier is paused, not widened (#1823)."""
    ticket_tier = _ticket_tier(event, "Members only", tier)
    before = ticket_tier.updated_at

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is True
    assert ticket_tier.restricted_to_membership_tiers.count() == 0
    assert ticket_tier.updated_at > before


def test_delete_keeps_ticket_tier_with_another_restricting_tier(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier that another membership tier still restricts is left as it is."""
    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    ticket_tier = _ticket_tier(event, "Two tiers", tier, other)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False
    assert list(ticket_tier.restricted_to_membership_tiers.all()) == [other]


def test_delete_leaves_unrestricted_ticket_tier_alone(
    organization_owner_client: Client, organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """An unrelated ticket tier without restrictions stays on sale."""
    ticket_tier = _ticket_tier(event, "Open")

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 204
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False


def test_delete_service_returns_sole_restricted_tiers(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """The service returns the ticket tiers restricted only to the tier, paused ones included."""
    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    sole = _ticket_tier(event, "Sole", tier)
    already_paused = _ticket_tier(event, "Paused", tier, paused=True)
    _ticket_tier(event, "Shared", tier, other)
    _ticket_tier(event, "Open")

    result = organization_service.delete_membership_tier(tier).paused_ticket_tiers

    assert {tt.pk for tt in result} == {sole.pk, already_paused.pk}
    assert all(tt.sales_paused for tt in result)


def test_delete_blocked_by_protected_row_does_not_pause_ticket_tier(
    organization_owner_client: Client,
    organization: Organization,
    tier: MembershipTier,
    event: Event,
    subscriber: RevelUser,
) -> None:
    """A 409 rolls the pause back."""
    ticket_tier = _ticket_tier(event, "Members only", tier)
    OrganizationMembershipRequest.objects.create(organization=organization, user=subscriber, tier=tier)

    response = organization_owner_client.delete(_url(organization, tier))

    assert response.status_code == 409
    ticket_tier.refresh_from_db()
    assert ticket_tier.sales_paused is False
    assert list(ticket_tier.restricted_to_membership_tiers.all()) == [tier]


def test_delete_lock_order_ticket_tier_before_membership_tier(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """Lock order: ticket tiers, polls, members, records, the tier row; then NOWAIT members, records, plans (#1841)."""
    from polls.models import Poll
    from questionnaires.models import Questionnaire

    _ticket_tier(event, "Members only", tier)
    questionnaire = Questionnaire.objects.create(name="Poll Q")
    poll = Poll.objects.create(
        questionnaire=questionnaire, organization=organization, vote_visibility=ResourceVisibility.MEMBERS_ONLY
    )
    poll.vote_membership_tiers.set([tier])

    with CaptureQueriesContext(connection) as ctx:
        organization_service.delete_membership_tier(tier)

    locks = [q["sql"] for q in ctx.captured_queries if re.search(r"FOR (NO KEY )?UPDATE", q["sql"])]

    def lock_of(table: str) -> list[int]:
        return [i for i, sql in enumerate(locks) if re.search(rf'^SELECT .* FROM "{table}"', sql)]

    ticket, polls_, tier_row = lock_of("events_tickettier"), lock_of("polls_poll"), lock_of("events_membershiptier")
    members, records = lock_of("events_organizationmember"), lock_of("events_membershiprecord")
    plans = lock_of("events_membershipsubscriptionplan")
    assert len(ticket) == len(polls_) == len(tier_row) == len(plans) == 1
    assert len(members) == len(records) == 2
    assert ticket[0] < polls_[0] < members[0] < records[0] < tier_row[0] < members[1] < records[1] < plans[0]
    assert "FOR NO KEY UPDATE" in locks[ticket[0]] and "FOR NO KEY UPDATE" in locks[polls_[0]]
    for i in (*ticket, *polls_, *members, *records, *plans):
        assert re.search(r"ORDER BY (1|\S+\.\"id\") ASC FOR", locks[i]), locks[i]
    # From the tier row lock on, the delete never waits.
    for i in (members[1], records[1], plans[0]):
        assert "NOWAIT" in locks[i], locks[i]
    for i in (ticket[0], polls_[0], members[0], records[0], tier_row[0]):
        assert "NOWAIT" not in locks[i], locks[i]


def test_delete_refuses_when_a_ticket_tier_is_linked_during_the_delete(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A link that commits between the first read and the tier lock is not locked: 409, retry (#1823)."""
    from events.exceptions import MembershipTierInUseError
    from events.service import member_register_service

    sole = _ticket_tier(event, "Members only", tier)
    original = member_register_service.reopen_for_tier_deletion
    late: list[TicketTier] = []

    def link_late(t_: MembershipTier, *, nowait: bool = False) -> int:
        if not late:  # The first register pass only: the link appears between the first read and the tier lock.
            late.append(_ticket_tier(event, "Linked late", t_))
        return original(t_, nowait=nowait)

    with (
        patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=link_late),
        pytest.raises(MembershipTierInUseError),
    ):
        organization_service.delete_membership_tier(tier)

    assert late  # The side effect ran: the link appeared after the first read.
    assert MembershipTier.objects.filter(pk=tier.pk).exists()
    # The refusal comes before the pause, and the whole delete rolled back: the existing tier is untouched.
    sole.refresh_from_db()
    assert sole.sales_paused is False
    assert list(sole.restricted_to_membership_tiers.all()) == [tier]


def test_delete_does_not_pause_a_ticket_tier_unlinked_during_the_delete(
    organization: Organization, tier: MembershipTier, event: Event
) -> None:
    """A ticket tier moved to another membership tier after the first read keeps selling (#1823)."""
    from events.service import member_register_service

    other = MembershipTier.objects.create(organization=organization, name="Other Tier")
    moved = _ticket_tier(event, "Moved", tier)
    original = member_register_service.reopen_for_tier_deletion

    def move_link(t_: MembershipTier, *, nowait: bool = False) -> int:
        # An organizer edit that held the ticket tier before the delete's first read, and replaced the restriction,
        # commits while the delete waits for that row.
        moved.restricted_to_membership_tiers.set([other])
        return original(t_, nowait=nowait)

    with patch.object(member_register_service, "reopen_for_tier_deletion", side_effect=move_link):
        paused = organization_service.delete_membership_tier(tier).paused_ticket_tiers

    assert paused == []
    moved.refresh_from_db()
    assert moved.sales_paused is False
    assert list(moved.restricted_to_membership_tiers.all()) == [other]
