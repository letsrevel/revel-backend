"""Register transfer advisory lock, collision answer and subscribe owner lock (#1950, slice 1)."""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
)
from events.service import member_register_subscriptions
from events.service.member_register_linking import link_record
from events.service.member_register_reconciliation import merge_records
from events.service.subscription import core as subscription_core
from events.service.subscription import eligibility as subscription_eligibility
from events.service.subscription.stripe import checkout as stripe_checkout

from .conftest import RecordFactory, make_client

pytestmark = pytest.mark.django_db

SubStatus = MembershipSubscription.SubscriptionStatus
AppStatus = OrganizationMembershipRequest.Status
COLLISION_DETAIL = "This account got a live subscription in the meantime; reload and try again."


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
def account(django_user_model: type[RevelUser]) -> RevelUser:
    """A verified account whose email matches no register entry."""
    return django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )


def _sub(
    organization: Organization, plan: MembershipSubscriptionPlan, record: MembershipRecord | None, **extra: t.Any
) -> MembershipSubscription:
    fields: dict[str, t.Any] = {"plan": plan, "organization": organization, "status": SubStatus.PENDING}
    fields.update(record=record, **extra)
    return MembershipSubscription.objects.create(**fields)


def _sqls(ctx: CaptureQueriesContext) -> list[str]:
    return [q["sql"] for q in ctx.captured_queries]


def _advisory(sqls: list[str]) -> list[int]:
    return [i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock(7314004" in sql]


# ------------------------------------------------------------------------------------ A: unconditional lock


def test_create_subscription_takes_the_advisory_lock_without_any_accountless_row(
    plan: MembershipSubscriptionPlan, account: RevelUser
) -> None:
    with CaptureQueriesContext(connection) as ctx:
        subscription_core.create_subscription(plan, account)

    assert _advisory(_sqls(ctx))


def test_start_online_subscription_takes_the_advisory_lock_before_the_pending_for_update(
    plan: MembershipSubscriptionPlan, account: RevelUser
) -> None:
    """The lock is unconditional and precedes the PENDING-row FOR UPDATE in the resume helper (#1950 G)."""
    MembershipSubscriptionPlan.objects.filter(pk=plan.pk).update(
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE
    )
    plan.refresh_from_db()
    _sub(plan.tier.organization, plan, None, user=account)
    with (
        patch.object(stripe_checkout, "require_stripe_connected"),
        patch("events.service.subscription.sales.ensure_plan_on_sale"),
        CaptureQueriesContext(connection) as ctx,
        patch.object(stripe_checkout, "ensure_stripe_price"),
        patch.object(stripe_checkout, "ensure_customer_profile"),
        pytest.raises(Exception),  # noqa: B017  # the Stripe session call is not mocked; only the lock order matters
    ):
        stripe_checkout.start_online_subscription(plan, account)

    sqls = _sqls(ctx)
    lock = _advisory(sqls)
    pending_lock = [
        i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql and 'FROM "events_membershipsubscription"' in sql
    ]
    assert lock and pending_lock, sqls
    assert lock[0] < pending_lock[0]


def test_link_record_takes_the_advisory_lock(
    make_record: RecordFactory, account: RevelUser, organization: Organization
) -> None:
    record = make_record()
    with CaptureQueriesContext(connection) as ctx:
        link_record(record, account)

    assert _advisory(_sqls(ctx))


def test_approval_link_takes_the_advisory_lock(
    make_record: RecordFactory, account: RevelUser, organization: Organization
) -> None:
    from events.service.organization_service.membership import _link_register_entry_to_applicant

    record = make_record()
    request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)
    with CaptureQueriesContext(connection) as ctx:
        _link_register_entry_to_applicant(record, request, can_manage_subscriptions=True)

    assert _advisory(_sqls(ctx))


def test_merge_into_a_linked_survivor_takes_the_advisory_lock(
    make_record: RecordFactory, account: RevelUser, organization: Organization, link_tier: MembershipTier
) -> None:
    survivor = make_record(user=account, email="acct@example.com")
    OrganizationMember.objects.create(
        organization=organization, user=account, tier=link_tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )
    absorbed = make_record(email="other@example.com")
    with CaptureQueriesContext(connection) as ctx:
        merge_records(survivor, absorbed, can_manage_subscriptions=True)

    assert _advisory(_sqls(ctx))


# ------------------------------------------------------------------------------------ B/F: collision is a 409


def test_claim_collision_at_transfer_time_is_409_and_nothing_moves(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    account: RevelUser,
) -> None:
    record = make_record(invite_token="tok")
    entry_sub = _sub(organization, plan, record)
    _sub(organization, plan, None, user=account)  # the account's own live subscription

    with patch.object(member_register_subscriptions, "collides", return_value=False):
        response = make_client(account).post(reverse("api:claim_member_register_invite", kwargs={"token": "tok"}))

    assert response.status_code == 409, response.content
    assert response.json()["detail"] == COLLISION_DETAIL
    entry_sub.refresh_from_db()
    record.refresh_from_db()
    assert entry_sub.user_id is None
    assert record.user_id is None and record.invite_token == "tok"


def test_approval_with_link_record_collision_is_409_and_nothing_moves(
    owner_client: Client,
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    account: RevelUser,
    link_tier: MembershipTier,
) -> None:
    record = make_record()
    entry_sub = _sub(organization, plan, record)
    _sub(organization, plan, None, user=account)
    application = OrganizationMembershipRequest.objects.create(organization=organization, user=account, tier=link_tier)

    url = reverse("api:approve_membership_request", kwargs={"slug": organization.slug, "request_id": application.pk})
    with patch.object(member_register_subscriptions, "collides", return_value=False):
        response = owner_client.post(
            url, data={"link_record_id": str(record.pk), "force": True}, content_type="application/json"
        )

    assert response.status_code == 409, response.content
    assert response.json()["detail"] == COLLISION_DETAIL
    entry_sub.refresh_from_db()
    record.refresh_from_db()
    application.refresh_from_db()
    assert entry_sub.user_id is None and record.user_id is None
    assert application.status == AppStatus.PENDING


def test_merge_collision_at_transfer_time_raises_the_collision_error_and_moves_nothing(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    account: RevelUser,
    link_tier: MembershipTier,
) -> None:
    from events.exceptions import SubscriptionTransferCollisionError

    survivor = make_record(user=account, email="acct@example.com")
    OrganizationMember.objects.create(
        organization=organization, user=account, tier=link_tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )
    absorbed = make_record(email="other@example.com")
    entry_sub = _sub(organization, plan, absorbed)
    _sub(organization, plan, None, user=account)

    with patch.object(member_register_subscriptions, "collides", return_value=False):
        with pytest.raises(SubscriptionTransferCollisionError):
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

    entry_sub.refresh_from_db()
    absorbed.refresh_from_db()
    assert entry_sub.user_id is None
    assert absorbed.merged_into_id is None


# ------------------------------------------------------------------------------------ 5: subscribe locks first


def test_subscribe_locks_the_applications_subscription_before_the_gate_reads_the_application(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    make_record: RecordFactory,
    account: RevelUser,
) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save(update_fields=["visibility", "accept_membership_requests"])
    record = make_record()
    sub = _sub(organization, plan, record, user=account)
    OrganizationMembershipRequest.objects.create(
        organization=organization,
        user=account,
        plan=plan,
        tier=plan.tier,
        status=AppStatus.APPROVED,
        subscription=sub,
    )

    with CaptureQueriesContext(connection) as ctx:
        subscription_eligibility.subscribe_to_plan(plan, account)

    sqls = _sqls(ctx)
    lock = [i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql and 'FROM "events_membershipsubscription"' in sql]
    read = [
        i for i, sql in enumerate(sqls) if 'FROM "events_organizationmembershiprequest"' in sql and "DISTINCT ON" in sql
    ]
    assert lock and read, sqls
    assert lock[0] < read[0]
