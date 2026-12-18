"""A scheduled cancellation (``cancel_at_period_end``) survives every owner change (#1950).

Decision by the lead: link/claim, unlink and the hand-back to a survivor keep the flag. These tests pin that.
"""

import typing as t
from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
)
from events.service.member_register_linking import LinkOutcome, link_record
from events.service.member_register_reconciliation import merge_records, unlink_record

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db

SubStatus = MembershipSubscription.SubscriptionStatus


@pytest.fixture
def make_scheduled_sub(
    organization: Organization, link_tier: MembershipTier
) -> t.Callable[[MembershipRecord], MembershipSubscription]:
    """An ACTIVE OFFLINE subscription on the entry, with a scheduled cancellation."""
    plan = MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )

    def _make(record: MembershipRecord) -> MembershipSubscription:
        return MembershipSubscription.objects.create(
            plan=plan,
            organization=organization,
            status=SubStatus.ACTIVE,
            record=record,
            cancel_at_period_end=True,
        )

    return _make


def test_link_keeps_the_scheduled_cancellation(
    make_record: RecordFactory,
    make_scheduled_sub: t.Callable[[MembershipRecord], MembershipSubscription],
    claimant: RevelUser,
) -> None:
    """Pins existing behaviour: transfer_to_account on a claim keeps the flag."""
    record = make_record(invite_token="tok")
    sub = make_scheduled_sub(record)

    assert link_record(record, claimant, token="tok").outcome == LinkOutcome.LINKED

    sub.refresh_from_db()
    assert sub.user_id == claimant.pk
    assert sub.cancel_at_period_end is True


def test_unlink_keeps_the_scheduled_cancellation(
    make_record: RecordFactory,
    make_scheduled_sub: t.Callable[[MembershipRecord], MembershipSubscription],
    claimant: RevelUser,
) -> None:
    """Pins existing behaviour: hand_back_to_record on an unlink keeps the flag."""
    record = make_record(invite_token="tok")
    sub = make_scheduled_sub(record)
    link_record(record, claimant, token="tok")
    sub.refresh_from_db()
    assert sub.user_id == claimant.pk

    # May need ``can_manage_subscriptions=True`` once unlink_record requires it (#1950).
    unlink_record(MembershipRecord.objects.get(pk=record.pk))

    sub.refresh_from_db()
    assert sub.user_id is None
    assert sub.record_id == record.pk
    assert sub.cancel_at_period_end is True


def test_hand_back_to_survivor_keeps_the_scheduled_cancellation(
    organization: Organization,
    link_tier: MembershipTier,
    make_record: RecordFactory,
    make_scheduled_sub: t.Callable[[MembershipRecord], MembershipSubscription],
    django_user_model: type[RevelUser],
) -> None:
    """Pins existing behaviour: hand_back_absorbed_to_survivor keeps the flag."""
    account = django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )
    survivor = make_record(user=account, full_name="Survivor", email="acct@example.com")
    OrganizationMember.objects.create(
        organization=organization, user=account, tier=link_tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )
    absorbed = make_record(full_name="Dup", email="dup@example.com")
    sub = make_scheduled_sub(absorbed)
    merge_records(survivor, absorbed)
    sub.refresh_from_db()
    assert sub.user_id == account.pk

    # May need ``can_manage_subscriptions=True`` once unlink_record requires it (#1950).
    unlink_record(MembershipRecord.objects.get(pk=survivor.pk))

    sub.refresh_from_db()
    assert sub.user_id is None
    assert sub.record_id == survivor.pk
    assert sub.cancel_at_period_end is True
