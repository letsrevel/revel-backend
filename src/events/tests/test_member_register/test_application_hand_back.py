"""A hand-back of an entry-origin subscription detaches the former owner's application (#1874, review round 3).

An applicant that claimed an invite got the register entry's never-paid subscription, and an approval of the
application reused it. After an unlink the row belongs to the entry (or to the next account): the first
applicant must not cancel it, and a payment on it must not settle their application.
"""

from decimal import Decimal

import pytest

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
)
from events.service import member_register_subscriptions
from events.service.member_register_linking import link_record
from events.service.member_register_reconciliation import unlink_record
from events.service.membership_manager.service import cancel_application
from events.service.subscription.core import record_payment
from events.service.subscription.offline import open_offline_subscription

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db

SubStatus = MembershipSubscription.SubscriptionStatus
AppStatus = OrganizationMembershipRequest.Status


@pytest.fixture
def plan(link_tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An OFFLINE plan on the register tier."""
    return MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Yearly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


@pytest.fixture
def other_account(django_user_model: type[RevelUser]) -> RevelUser:
    """The account the entry is linked to after the first applicant."""
    return django_user_model.objects.create_user(
        username="next@example.com", email="next@example.com", password="pw", email_verified=True
    )


@pytest.fixture
def claimed(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    claimant: RevelUser,
) -> tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest]:
    """Entry R with a never-paid subscription S; the applicant claims R and staff approve the application (reuses S)."""
    record = make_record(invite_token="tok")
    sub = MembershipSubscription.objects.create(
        plan=plan, organization=organization, status=SubStatus.PENDING, record=record
    )
    application = OrganizationMembershipRequest.objects.create(
        organization=organization, user=claimant, plan=plan, tier=plan.tier
    )
    link_record(record, claimant, token="tok")
    open_offline_subscription(plan, claimant, application=application)
    record.refresh_from_db()
    application.refresh_from_db()
    assert application.subscription_id == sub.pk and application.status == AppStatus.APPROVED
    return record, sub, application


def test_unlink_detaches_the_application_and_keeps_its_status(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    record, sub, application = claimed

    unlink_record(record)

    application.refresh_from_db()
    assert application.subscription_id is None
    assert application.status == AppStatus.APPROVED
    sub.refresh_from_db()
    assert sub.user_id is None


def test_erased_account_hand_back_detaches_the_application(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], claimant: RevelUser
) -> None:
    _, sub, application = claimed

    assert member_register_subscriptions.hand_back_for_erased_account(claimant) == 1

    application.refresh_from_db()
    assert application.subscription_id is None
    assert application.status == AppStatus.APPROVED


def test_payment_after_relink_does_not_settle_the_first_applicants_application(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    record, sub, application = claimed
    unlink_record(record)
    record.refresh_from_db()
    record.invite_token = "tok2"
    record.save(update_fields=["invite_token"])
    link_record(record, other_account, token="tok2")
    sub.refresh_from_db()
    assert sub.user_id == other_account.pk

    record_payment(sub, amount=Decimal("10.00"), currency="EUR", recorded_by=None)

    application.refresh_from_db()
    assert application.status == AppStatus.APPROVED  # not COMPLETED


def test_cancelling_a_stale_application_leaves_the_handed_back_subscription_alone(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest], other_account: RevelUser
) -> None:
    """Even when the application still points at the row (a stale link), the cancel skips a row it no longer owns."""
    record, sub, application = claimed
    unlink_record(record)
    record.refresh_from_db()
    record.invite_token = "tok2"
    record.save(update_fields=["invite_token"])
    link_record(record, other_account, token="tok2")
    OrganizationMembershipRequest.objects.filter(pk=application.pk).update(subscription=sub)  # stale link
    application.refresh_from_db()

    cancelled = cancel_application(application)

    assert cancelled.status == AppStatus.CANCELLED
    sub.refresh_from_db()
    assert sub.status == SubStatus.PENDING
    assert sub.user_id == other_account.pk


def test_the_owner_still_cancels_their_own_never_paid_subscription(
    claimed: tuple[MembershipRecord, MembershipSubscription, OrganizationMembershipRequest],
) -> None:
    _, sub, application = claimed

    cancel_application(application)

    sub.refresh_from_db()
    assert sub.status == SubStatus.CANCELLED
