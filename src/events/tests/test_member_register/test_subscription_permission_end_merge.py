"""End and merge of a register entry that owns a live account-less subscription need ``manage_subscriptions`` (#1874).

Ending cancels the subscription and a merge moves it, so ``manage_members`` alone is not enough (the standing
rule: subscription actions need ``manage_subscriptions`` in addition to ``manage_members``).
"""

import typing as t
from decimal import Decimal

import pytest
from django.test.client import Client
from django.test.utils import override_settings
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationStaff,
)

from .conftest import RecordFactory, make_client

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

SubStatus = MembershipSubscription.SubscriptionStatus


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    """Turn the feature flag on for the test."""
    with override_settings(FEATURE_ACCOUNTLESS_SUBSCRIPTIONS=True):
        yield


@pytest.fixture
def plan(link_tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An OFFLINE plan on the register tier."""
    return MembershipSubscriptionPlan.objects.create(
        tier=link_tier,
        name="Offline",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )


@pytest.fixture
def members_only(organization: Organization, organization_staff_user: RevelUser) -> Client:
    """Staff with ``manage_members`` only."""
    OrganizationStaff.objects.create(
        organization=organization, user=organization_staff_user, permissions={"default": {"manage_members": True}}
    )
    return make_client(organization_staff_user)


@pytest.fixture
def both(organization: Organization, organization_staff_user: RevelUser) -> Client:
    """Staff with ``manage_members`` and ``manage_subscriptions``."""
    OrganizationStaff.objects.create(
        organization=organization,
        user=organization_staff_user,
        permissions={"default": {"manage_members": True, "manage_subscriptions": True}},
    )
    return make_client(organization_staff_user)


def _attach(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    record: MembershipRecord,
    status: str = SubStatus.PENDING,
) -> MembershipSubscription:
    return MembershipSubscription.objects.create(plan=plan, organization=organization, status=status, record=record)


def _end(client: Client, organization: Organization, record: MembershipRecord) -> t.Any:
    url = reverse("api:end_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})
    return client.post(url, data={"reason": "cancelled"}, content_type="application/json")


def _merge(client: Client, organization: Organization, survivor: MembershipRecord, absorbed: MembershipRecord) -> t.Any:
    url = reverse("api:merge_member_register_record", kwargs={"slug": organization.slug, "record_id": survivor.pk})
    return client.post(url, data={"absorbed_record_id": str(absorbed.pk)}, content_type="application/json")


class TestEnd:
    def test_members_only_is_refused_with_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        sub = _attach(organization, plan, record)

        assert _end(members_only, organization, record).status_code == 403

        record.refresh_from_db()
        sub.refresh_from_db()
        assert record.valid_until is None
        assert sub.status == SubStatus.PENDING

    @pytest.mark.parametrize("terminal", [False, True])
    def test_members_only_succeeds_without_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        terminal: bool,
    ) -> None:
        record = make_record()
        if terminal:
            _attach(organization, plan, record, SubStatus.CANCELLED)

        assert _end(members_only, organization, record).status_code == 200

    def test_both_permissions_succeed_with_a_live_subscription(
        self,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        _attach(organization, plan, record)

        assert _end(both, organization, record).status_code == 200


class TestMerge:
    @pytest.mark.parametrize("side", ["absorbed", "survivor"])
    def test_members_only_is_refused_with_a_live_subscription_on_either_side(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        side: str,
    ) -> None:
        survivor = make_record()
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = _attach(organization, plan, absorbed if side == "absorbed" else survivor)

        assert _merge(members_only, organization, survivor, absorbed).status_code == 403

        absorbed.refresh_from_db()
        sub.refresh_from_db()
        assert absorbed.merged_into_id is None
        assert sub.status == SubStatus.PENDING

    def test_members_only_succeeds_without_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        survivor = make_record()
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        _attach(organization, plan, absorbed, SubStatus.CANCELLED)

        assert _merge(members_only, organization, survivor, absorbed).status_code == 200

    @pytest.mark.parametrize("side", ["absorbed", "survivor"])
    def test_both_permissions_succeed_with_a_live_subscription(
        self,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        side: str,
    ) -> None:
        survivor = make_record()
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        _attach(organization, plan, absorbed if side == "absorbed" else survivor)

        assert _merge(both, organization, survivor, absorbed).status_code == 200
