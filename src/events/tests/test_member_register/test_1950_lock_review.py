"""Lock-order and authority edges found in the lock review (#1950)."""

import typing as t
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
)
from events.service import member_register_admin_service as admin_service
from events.service import member_register_subscriptions
from events.service.subscription import eligibility as subscription_eligibility
from events.service.subscription import register as subscription_register
from events.service.subscription.stripe import checkout as stripe_checkout

from .conftest import RecordFactory

SubStatus = MembershipSubscription.SubscriptionStatus
Method = MembershipSubscriptionPlan.PaymentMethod
SUB_LOCK = 'FROM "events_membershipsubscription"'


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    """Turn the feature flag on for the test."""
    with override_settings(FEATURE_ACCOUNTLESS_SUBSCRIPTIONS=True):
        yield


@pytest.fixture
def make_plan(link_tier: MembershipTier) -> t.Callable[..., MembershipSubscriptionPlan]:
    """Create a plan on the register tier (override any field through kwargs)."""

    def _make(**extra: t.Any) -> MembershipSubscriptionPlan:
        fields: dict[str, t.Any] = {
            "tier": link_tier,
            "name": "Plan",
            "price": Decimal("10"),
            "currency": "EUR",
            "period_unit": MembershipSubscriptionPlan.PeriodUnit.MONTH,
            "payment_method": Method.OFFLINE,
        }
        fields.update(extra)
        return MembershipSubscriptionPlan.objects.create(**fields)

    return _make


@pytest.fixture
def account(django_user_model: type[RevelUser]) -> RevelUser:
    """A verified account."""
    return django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )


def _sqls(ctx: CaptureQueriesContext) -> list[str]:
    return [q["sql"] for q in ctx.captured_queries]


def _first(sqls: list[str], *needles: str) -> int:
    return next(i for i, sql in enumerate(sqls) if all(n in sql for n in needles))


def _advisory(sqls: list[str]) -> int:
    return _first(sqls, "pg_advisory_xact_lock(7314004")


def _open_org(organization: Organization) -> None:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save(update_fields=["visibility", "accept_membership_requests"])


# ------------------------------------------------------------------------------------ 1: OFFLINE user row first


@pytest.mark.django_db
def test_offline_subscribe_locks_user_row_then_advisory_then_subscriptions(
    organization: Organization, make_plan: t.Callable[..., MembershipSubscriptionPlan], account: RevelUser
) -> None:
    """Finding 1: the account row precedes the advisory lock and the subscription locks."""
    _open_org(organization)
    plan = make_plan()
    with CaptureQueriesContext(connection) as ctx:
        subscription_eligibility.subscribe_to_plan(plan, account)
    sqls = _sqls(ctx)
    user_lock = _first(sqls, 'FROM "accounts_reveluser"', "FOR NO KEY UPDATE")
    assert user_lock < _advisory(sqls) < _first(sqls, SUB_LOCK, "FOR UPDATE")


@pytest.mark.django_db
def test_online_subscribe_takes_no_account_row_lock(
    organization: Organization, make_plan: t.Callable[..., MembershipSubscriptionPlan], account: RevelUser
) -> None:
    """Finding 1: no account row is held across the Stripe calls of an ONLINE checkout."""
    _open_org(organization)
    plan = make_plan(payment_method=Method.ONLINE)
    sub = MagicMock(spec=MembershipSubscription)
    with (
        patch.object(stripe_checkout, "start_online_subscription", return_value=(sub, "https://x")),
        patch.object(
            subscription_eligibility, "_ensure_plan_eligibility", return_value=MagicMock(current_application=None)
        ),
        CaptureQueriesContext(connection) as ctx,
    ):
        subscription_eligibility.subscribe_to_plan(plan, account)
    sqls = _sqls(ctx)
    assert _advisory(sqls) >= 0
    assert not [s for s in sqls if 'FROM "accounts_reveluser"' in s and "FOR NO KEY UPDATE" in s]


# ------------------------------------------------------------------------------------ 4: one subscription statement


@pytest.mark.django_db
def test_subscribe_first_subscription_lock_covers_the_users_own_rows(
    organization: Organization, make_plan: t.Callable[..., MembershipSubscriptionPlan], account: RevelUser
) -> None:
    """Finding 4: the first FOR UPDATE on subscriptions also covers the user's own non-terminal rows."""
    _open_org(organization)
    plan = make_plan()
    MembershipSubscription.objects.create(
        plan=plan, organization=organization, user=account, status=SubStatus.PENDING, record=None
    )
    with CaptureQueriesContext(connection) as ctx:
        subscription_eligibility.subscribe_to_plan(plan, account)
    sqls = _sqls(ctx)
    first = sqls[_first(sqls, SUB_LOCK, "FOR UPDATE")]
    assert '"events_membershipsubscription"."user_id" = ' in first
    assert '"events_membershipsubscription"."organization_id" = ' in first


# ------------------------------------------------------------------------------------ 7: lock outside a transaction


@pytest.mark.django_db(transaction=True)
def test_lock_register_transfer_outside_a_transaction_raises(organization: Organization, account: RevelUser) -> None:
    """Finding 7: transaction=True leaves autocommit on, so the xact lock would be released at once."""
    with pytest.raises(RuntimeError):
        member_register_subscriptions.lock_register_transfer(organization.pk, account.pk)


# ------------------------------------------------------------------------------------ 2: stale owner


@pytest.mark.django_db
@pytest.mark.usefixtures("flag_on")
def test_update_record_with_a_stale_owner_answers_409_and_keeps_the_subscription(
    organization: Organization,
    make_plan: t.Callable[..., MembershipSubscriptionPlan],
    make_record: RecordFactory,
    account: RevelUser,
) -> None:
    """Finding 2: the entry was unlinked after the caller read it; the live row must not be cancelled unchecked."""
    plan = make_plan()
    record = make_record()  # account-less in the DB
    sub = MembershipSubscription.objects.create(
        plan=plan, organization=organization, user=None, record=record, status=SubStatus.PENDING
    )
    stale = MembershipRecord.objects.get(pk=record.pk)
    stale.user = account  # the caller still sees the entry as linked

    with pytest.raises(HttpError) as exc:
        admin_service.update_record(stale, {"valid_until": timezone.now()}, can_manage_subscriptions=False)

    assert exc.value.status_code == 409
    sub.refresh_from_db()
    assert sub.status == SubStatus.PENDING
    assert MembershipRecord.objects.get(pk=record.pk).valid_until is None


# ------------------------------------------------------------------------------------ 5: plan before record


@pytest.mark.django_db
@pytest.mark.usefixtures("flag_on")
def test_create_record_subscription_locks_a_capped_plan_before_the_record(
    make_plan: t.Callable[..., MembershipSubscriptionPlan], make_record: RecordFactory
) -> None:
    """Finding 5: create_subscription holds the plan and then reaches the record, so this path matches it."""
    plan = make_plan(max_subscriptions=5)
    record = make_record()
    with CaptureQueriesContext(connection) as ctx:
        subscription_register.create_record_subscription(record, plan)
    sqls = _sqls(ctx)
    plan_lock = _first(sqls, 'FROM "events_membershipsubscriptionplan"', "FOR NO KEY UPDATE")
    record_lock = _first(sqls, 'FROM "events_membershiprecord"', "FOR NO KEY UPDATE")
    assert plan_lock < record_lock
