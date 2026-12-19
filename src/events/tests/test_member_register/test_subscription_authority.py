"""Staff actions that directly cancel or move a live register-origin subscription need ``manage_subscriptions`` (#1874).

End or a ``valid_until`` edit of an account-less entry, a merge that moves the absorbed entry's row, an unlink that
hands a row back and approve-and-link cancel or move the subscription, so ``manage_members`` alone is not enough.
A live row that stays where it is (the survivor's own) needs no extra right (#1950). The cases that add the
linked-entry end, the tier-change successor and the membership-loss cascade are in ``test_1950_authority.py``.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.test.client import Client
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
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
    def test_members_only_is_refused_when_the_absorbed_entry_has_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        survivor = make_record()
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = _attach(organization, plan, absorbed)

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


def _patch(client: Client, organization: Organization, record: MembershipRecord, **body: t.Any) -> t.Any:
    url = reverse("api:update_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})
    return client.patch(url, data=body, content_type="application/json")


def _unlink(client: Client, organization: Organization, record: MembershipRecord) -> t.Any:
    url = reverse("api:unlink_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})
    return client.post(url, content_type="application/json")


def _approve(client: Client, organization: Organization, application: t.Any, record: MembershipRecord) -> t.Any:
    url = reverse("api:approve_membership_request", kwargs={"slug": organization.slug, "request_id": application.pk})
    return client.post(url, data={"link_record_id": str(record.pk)}, content_type="application/json")


def _account(django_user_model: type[RevelUser], email: str) -> RevelUser:
    return django_user_model.objects.create_user(username=email, email=email, password="pw", email_verified=True)


class TestValidUntilEdit:
    def test_members_only_is_refused_with_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        sub = _attach(organization, plan, record)

        response = _patch(members_only, organization, record, valid_until=timezone.now().isoformat())

        assert response.status_code == 403
        record.refresh_from_db()
        sub.refresh_from_db()
        assert record.valid_until is None
        assert sub.status == SubStatus.PENDING

    def test_members_only_name_edit_succeeds_with_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        _attach(organization, plan, record)

        assert _patch(members_only, organization, record, full_name="Renamed").status_code == 200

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

        assert _patch(members_only, organization, record, valid_until=timezone.now().isoformat()).status_code == 200

    def test_both_permissions_succeed_with_a_live_subscription(
        self,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        _attach(organization, plan, record)

        assert _patch(both, organization, record, valid_until=timezone.now().isoformat()).status_code == 200


class TestUnlink:
    @pytest.fixture
    def linked(
        self,
        organization: Organization,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        django_user_model: type[RevelUser],
    ) -> MembershipRecord:
        """A linked open entry (the account owns the access row)."""
        account = _account(django_user_model, "acct@example.com")
        record = make_record(user=account, email="acct@example.com", valid_from=timezone.now() - timedelta(days=5))
        OrganizationMember.objects.create(
            organization=organization, user=account, tier=link_tier, status=OrganizationMember.MembershipStatus.ACTIVE
        )
        return record

    @pytest.fixture
    def absorbed(self, linked: MembershipRecord, make_record: RecordFactory) -> MembershipRecord:
        """An entry merged into ``linked``."""
        record = make_record(full_name="Dup", email="dup@example.com")
        record.merged_into = linked
        record.save(update_fields=["merged_into"])
        return record

    def _attach_on_account(
        self,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        origin: MembershipRecord,
        account: RevelUser,
        status: str = SubStatus.PENDING,
    ) -> MembershipSubscription:
        return MembershipSubscription.objects.create(
            plan=plan, organization=organization, status=status, record=origin, user=account
        )

    @pytest.mark.parametrize("case", ["linked", "absorbed"])
    def test_members_only_is_refused_with_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        absorbed: MembershipRecord,
        case: str,
    ) -> None:
        origin = linked if case == "linked" else absorbed
        sub = self._attach_on_account(organization, plan, origin, t.cast(RevelUser, linked.user))

        assert _unlink(members_only, organization, origin).status_code == 403

        linked.refresh_from_db()
        absorbed.refresh_from_db()
        sub.refresh_from_db()
        assert linked.user_id is not None
        assert absorbed.merged_into_id == linked.pk
        assert (sub.user_id, sub.status) == (linked.user_id, SubStatus.PENDING)

    @pytest.mark.parametrize("case", ["linked", "absorbed"])
    @pytest.mark.parametrize("terminal", [False, True])
    def test_members_only_succeeds_without_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        absorbed: MembershipRecord,
        case: str,
        terminal: bool,
    ) -> None:
        origin = linked if case == "linked" else absorbed
        if terminal:
            self._attach_on_account(organization, plan, origin, t.cast(RevelUser, linked.user), SubStatus.CANCELLED)

        assert _unlink(members_only, organization, origin).status_code == 200

    @pytest.mark.parametrize("case", ["linked", "absorbed"])
    def test_both_permissions_succeed_with_a_live_subscription(
        self,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        absorbed: MembershipRecord,
        case: str,
    ) -> None:
        origin = linked if case == "linked" else absorbed
        self._attach_on_account(organization, plan, origin, t.cast(RevelUser, linked.user))

        assert _unlink(both, organization, origin).status_code == 200


class TestApproveAndLink:
    def _application(
        self, organization: Organization, link_tier: MembershipTier, django_user_model: type[RevelUser]
    ) -> OrganizationMembershipRequest:
        user = django_user_model.objects.create_user(
            username="pat@example.com", email="pat@example.com", password="pw", email_verified=False
        )
        return OrganizationMembershipRequest.objects.create(organization=organization, user=user, tier=link_tier)

    def test_members_only_is_refused_with_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        django_user_model: type[RevelUser],
    ) -> None:
        record = make_record(email="different@example.com")
        sub = _attach(organization, plan, record)
        application = self._application(organization, link_tier, django_user_model)

        assert _approve(members_only, organization, application, record).status_code == 403

        record.refresh_from_db()
        sub.refresh_from_db()
        application.refresh_from_db()
        assert record.user_id is None
        assert sub.user_id is None
        assert application.status == OrganizationMembershipRequest.Status.PENDING

    @pytest.mark.parametrize("terminal", [False, True])
    def test_members_only_succeeds_without_a_live_subscription(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        django_user_model: type[RevelUser],
        terminal: bool,
    ) -> None:
        record = make_record(email="different@example.com")
        if terminal:
            _attach(organization, plan, record, SubStatus.CANCELLED)
        application = self._application(organization, link_tier, django_user_model)

        assert _approve(members_only, organization, application, record).status_code == 204

    def test_both_permissions_succeed_with_a_live_subscription(
        self,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        django_user_model: type[RevelUser],
    ) -> None:
        record = make_record(email="different@example.com")
        _attach(organization, plan, record)
        application = self._application(organization, link_tier, django_user_model)

        assert _approve(both, organization, application, record).status_code == 204
