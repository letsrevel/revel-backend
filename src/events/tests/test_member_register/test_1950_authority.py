"""Who needs ``manage_subscriptions`` for a register action, and when (#1950, slice 2).

Staff need it (in addition to ``manage_members``) only when the transition DIRECTLY cancels or moves a LIVE
register subscription. The check runs in the service on the locked rows, never on an unlocked read in the
controller. A subscription cancelled only through the membership-loss cascade needs ``manage_members`` alone.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import SubscriptionAuthorityRequiredError
from events.models import (
    Blacklist,
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    Refund,
)
from events.service import member_register_admin_service as admin_service
from notifications.enums import NotificationType
from notifications.signals import notification_requested

from .conftest import RecordFactory, assert_subscription_locked_first, make_client

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

SubStatus = MembershipSubscription.SubscriptionStatus
DAY = timedelta(days=1)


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
def both(organization: Organization, django_user_model: type[RevelUser]) -> Client:
    """Another staff member with ``manage_members`` and ``manage_subscriptions``."""
    user = django_user_model.objects.create_user(
        username="both@example.com", email="both@example.com", password="pw", email_verified=True
    )
    OrganizationStaff.objects.create(
        organization=organization,
        user=user,
        permissions={"default": {"manage_members": True, "manage_subscriptions": True}},
    )
    return make_client(user)


@pytest.fixture
def account(django_user_model: type[RevelUser]) -> RevelUser:
    """An account that owns a linked entry."""
    return django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )


@pytest.fixture
def linked(
    organization: Organization, link_tier: MembershipTier, make_record: RecordFactory, account: RevelUser
) -> MembershipRecord:
    """An open linked entry whose account holds an ACTIVE access row."""
    record = make_record(user=account, email=account.email, valid_from=timezone.now() - 5 * DAY)
    OrganizationMember.objects.create(
        organization=organization, user=account, tier=link_tier, status=OrganizationMember.MembershipStatus.ACTIVE
    )
    return record


def _sub(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    record: MembershipRecord,
    user: RevelUser | None = None,
    status: str = SubStatus.PENDING,
) -> MembershipSubscription:
    return MembershipSubscription.objects.create(
        plan=plan, organization=organization, status=status, record=record, user=user
    )


def _url(name: str, organization: Organization, **kwargs: t.Any) -> str:
    return reverse(f"api:{name}", kwargs={"slug": organization.slug, **kwargs})


def _end(client: Client, organization: Organization, record: MembershipRecord) -> t.Any:
    url = _url("end_member_register_record", organization, record_id=record.pk)
    return client.post(url, data={"reason": "cancelled"}, content_type="application/json")


def _patch_until(client: Client, organization: Organization, record: MembershipRecord) -> t.Any:
    url = _url("update_member_register_record", organization, record_id=record.pk)
    return client.patch(url, data={"valid_until": timezone.now().isoformat()}, content_type="application/json")


def _unlink(client: Client, organization: Organization, record: MembershipRecord) -> t.Any:
    return client.post(_url("unlink_member_register_record", organization, record_id=record.pk))


def _merge(client: Client, organization: Organization, survivor: MembershipRecord, absorbed: MembershipRecord) -> t.Any:
    url = _url("merge_member_register_record", organization, record_id=survivor.pk)
    return client.post(url, data={"absorbed_record_id": str(absorbed.pk)}, content_type="application/json")


class TestAccountlessEntry:
    def test_end_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        sub = _sub(organization, plan, record)

        assert _end(members_only, organization, record).status_code == 403
        sub.refresh_from_db()
        assert sub.status == SubStatus.PENDING

        assert _end(both, organization, record).status_code == 200
        sub.refresh_from_db()
        assert sub.status == SubStatus.CANCELLED

    def test_valid_until_edit_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        record = make_record()
        sub = _sub(organization, plan, record)

        assert _patch_until(members_only, organization, record).status_code == 403
        sub.refresh_from_db()
        record.refresh_from_db()
        assert (sub.status, record.valid_until) == (SubStatus.PENDING, None)

        assert _patch_until(both, organization, record).status_code == 200
        sub.refresh_from_db()
        assert sub.status == SubStatus.CANCELLED

    def test_403_body_matches_the_route_level_denial(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        organization_staff_user: RevelUser,
    ) -> None:
        record = make_record()
        _sub(organization, plan, record)

        refused = _end(members_only, organization, record)
        # A route that is gated on ``manage_subscriptions`` itself answers with the same body.
        OrganizationStaff.objects.filter(user=organization_staff_user).update(
            permissions={"default": {"manage_members": True}}
        )
        route_level = members_only.post(
            _url("create_record_subscription", organization, record_id=record.pk),
            data={"plan_id": str(plan.pk)},
            content_type="application/json",
        )

        assert refused.status_code == route_level.status_code == 403
        assert refused.json()["detail"] == route_level.json()["detail"]

    def test_403_carries_a_stable_code_that_other_403s_do_not(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        organization_staff_user: RevelUser,
    ) -> None:
        """The frontend tells the missing-authority 403 from a plain permission denial by ``code`` (#1970)."""
        record = make_record()
        _sub(organization, plan, record)

        refused = _end(members_only, organization, record)
        assert refused.status_code == 403
        assert refused.json()["code"] == "subscription_authority_required"

        OrganizationStaff.objects.filter(user=organization_staff_user).update(
            permissions={"default": {"manage_members": True}}
        )
        route_level = members_only.post(
            _url("create_record_subscription", organization, record_id=record.pk),
            data={"plan_id": str(plan.pk)},
            content_type="application/json",
        )
        assert route_level.status_code == 403
        assert "code" not in route_level.json()


class TestLinkedEntryEnd:
    def test_end_of_a_linked_entry_needs_manage_members_only(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        account: RevelUser,
    ) -> None:
        sub = _sub(organization, plan, linked, account)

        assert _end(members_only, organization, linked).status_code == 200

        sub.refresh_from_db()
        member = OrganizationMember.objects.get(user=account, organization=organization)
        assert member.status == OrganizationMember.MembershipStatus.CANCELLED
        assert sub.status == SubStatus.CANCELLED  # the membership-loss cascade, not a direct cancel


class TestTierChangeSuccessor:
    """A subscription whose origin is a CLOSED predecessor of the same account is not the successor's to move."""

    @pytest.fixture
    def successor(
        self,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        link_tier: MembershipTier,
        linked: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
    ) -> MembershipRecord:
        predecessor = make_record(
            user=account,
            email=account.email,
            valid_from=timezone.now() - 40 * DAY,
            valid_until=timezone.now() - 5 * DAY,
            ended_reason=MembershipRecord.EndedReason.TIER_CHANGED,
        )
        _sub(organization, plan, predecessor, account)
        return linked

    def test_end_needs_manage_members_only(
        self, members_only: Client, organization: Organization, successor: MembershipRecord
    ) -> None:
        assert _end(members_only, organization, successor).status_code == 200

    def test_unlink_needs_manage_members_only(
        self, members_only: Client, organization: Organization, successor: MembershipRecord
    ) -> None:
        assert _unlink(members_only, organization, successor).status_code == 200


class TestUnlink:
    def test_unlink_that_hands_back_a_live_row_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        account: RevelUser,
    ) -> None:
        sub = _sub(organization, plan, linked, account)

        assert _unlink(members_only, organization, linked).status_code == 403
        linked.refresh_from_db()
        sub.refresh_from_db()
        assert linked.user_id == account.pk
        assert (sub.user_id, sub.status) == (account.pk, SubStatus.PENDING)

        assert _unlink(both, organization, linked).status_code == 200
        sub.refresh_from_db()
        assert sub.user_id is None
        assert sub.record_id == linked.pk

    def test_unmerge_that_hands_back_a_live_row_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
    ) -> None:
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        absorbed.merged_into = linked
        absorbed.save(update_fields=["merged_into"])
        sub = _sub(organization, plan, absorbed, account)

        assert _unlink(members_only, organization, absorbed).status_code == 403
        sub.refresh_from_db()
        assert sub.user_id == account.pk

        assert _unlink(both, organization, absorbed).status_code == 200
        sub.refresh_from_db()
        assert sub.user_id is None


class TestMerge:
    @pytest.mark.parametrize("survivor_linked", [True, False])
    def test_moving_a_live_row_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
        django_user_model: type[RevelUser],
        survivor_linked: bool,
    ) -> None:
        survivor = make_record()
        if survivor_linked:
            account = django_user_model.objects.create_user(
                username="s@example.com", email="s@example.com", password="pw", email_verified=True
            )
            survivor.user = account
            survivor.save(update_fields=["user"])
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = _sub(organization, plan, absorbed)

        assert _merge(members_only, organization, survivor, absorbed).status_code == 403
        absorbed.refresh_from_db()
        sub.refresh_from_db()
        assert absorbed.merged_into_id is None
        assert (sub.user_id, sub.record_id, sub.status) == (None, absorbed.pk, SubStatus.PENDING)

        assert _merge(both, organization, survivor, absorbed).status_code == 200

    def test_a_live_row_that_stays_on_the_survivor_needs_manage_members_only(
        self,
        members_only: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        make_record: RecordFactory,
    ) -> None:
        survivor = make_record()
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = _sub(organization, plan, survivor)

        assert _merge(members_only, organization, survivor, absorbed).status_code == 200

        sub.refresh_from_db()
        assert sub.status == SubStatus.PENDING


class TestApproveAndLink:
    def test_linking_a_live_row_needs_manage_subscriptions(
        self,
        members_only: Client,
        both: Client,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        account: RevelUser,
    ) -> None:
        from events.models import OrganizationMembershipRequest

        record = make_record(email="different@example.com")
        sub = _sub(organization, plan, record)
        application = OrganizationMembershipRequest.objects.create(
            organization=organization, user=account, tier=link_tier
        )
        url = _url("approve_membership_request", organization, request_id=application.pk)
        body = {"link_record_id": str(record.pk)}

        assert members_only.post(url, data=body, content_type="application/json").status_code == 403
        record.refresh_from_db()
        sub.refresh_from_db()
        application.refresh_from_db()
        assert (record.user_id, sub.user_id) == (None, None)
        assert application.status == OrganizationMembershipRequest.Status.PENDING

        assert both.post(url, data=body, content_type="application/json").status_code == 204
        sub.refresh_from_db()
        assert sub.user_id == account.pk


class TestMembershipLossCascade:
    """Losing the membership cancels the moved subscription through the cascade: ``manage_members`` is enough."""

    @pytest.fixture
    def moved(
        self,
        organization: Organization,
        plan: MembershipSubscriptionPlan,
        linked: MembershipRecord,
        account: RevelUser,
    ) -> MembershipSubscription:
        sub = _sub(organization, plan, linked, account, SubStatus.ACTIVE)
        now = timezone.now()
        MembershipPayment.objects.create(
            subscription=sub,
            amount=Decimal("10"),
            currency="EUR",
            period_start=now - DAY,
            period_end=now + 30 * DAY,
            occurred_at=now - DAY,
        )
        return sub

    def _assert_cascade(self, moved: MembershipSubscription, sent: list[dict[str, t.Any]]) -> None:
        moved.refresh_from_db()
        assert moved.status == SubStatus.CANCELLED
        assert Refund.objects.count() == 0
        payment = MembershipPayment.objects.get(subscription=moved)
        assert (payment.status, payment.refund_amount) == (MembershipPayment.PaymentStatus.SUCCEEDED, None)
        assert [s["notification_type"] for s in sent] == [NotificationType.SUBSCRIPTION_CANCELLATION_CONFIRMED]

    @pytest.fixture
    def sent(self) -> t.Iterator[list[dict[str, t.Any]]]:
        """The ``notification_requested`` signals sent while the test runs."""
        received: list[dict[str, t.Any]] = []

        def receiver(sender: t.Any, **kwargs: t.Any) -> None:
            received.append(kwargs)

        notification_requested.connect(receiver, weak=False)
        try:
            yield received
        finally:
            notification_requested.disconnect(receiver)

    def test_remove_member(
        self,
        members_only: Client,
        organization: Organization,
        account: RevelUser,
        moved: MembershipSubscription,
        sent: list[dict[str, t.Any]],
    ) -> None:
        response = members_only.delete(_url("remove_organization_member", organization, user_id=account.pk))

        assert response.status_code == 204
        self._assert_cascade(moved, sent)

    @pytest.mark.parametrize("target", ["CANCELLED", "BANNED"])
    def test_put_status(
        self,
        members_only: Client,
        organization: Organization,
        account: RevelUser,
        moved: MembershipSubscription,
        sent: list[dict[str, t.Any]],
        target: str,
    ) -> None:
        url = _url("update_organization_member", organization, user_id=account.pk)

        response = members_only.put(url, data={"status": target.lower()}, content_type="application/json")

        assert response.status_code == 200, response.content
        self._assert_cascade(moved, sent)

    def test_blacklist(
        self,
        members_only: Client,
        organization: Organization,
        account: RevelUser,
        moved: MembershipSubscription,
        sent: list[dict[str, t.Any]],
    ) -> None:
        url = _url("create_blacklist_entry", organization)

        response = members_only.post(url, data={"user_id": str(account.pk)}, content_type="application/json")

        assert response.status_code == 201, response.content
        assert Blacklist.objects.filter(organization=organization, user=account).exists()
        self._assert_cascade(moved, sent)


class TestServiceChecksLockedRows:
    """The service decides on the locked rows (no unlocked read in the controller: item D)."""

    def test_end_refuses_a_live_row_without_the_right(
        self, organization: Organization, plan: MembershipSubscriptionPlan, make_record: RecordFactory
    ) -> None:
        record = make_record()
        sub = _sub(organization, plan, record)

        with pytest.raises(SubscriptionAuthorityRequiredError):
            admin_service.end_record(
                record, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None, can_manage_subscriptions=False
            )

        sub.refresh_from_db()
        record.refresh_from_db()
        assert (sub.status, record.valid_until) == (SubStatus.PENDING, None)

    def test_end_ignores_a_terminal_row_without_the_right(
        self, organization: Organization, plan: MembershipSubscriptionPlan, make_record: RecordFactory
    ) -> None:
        record = make_record()
        _sub(organization, plan, record, status=SubStatus.CANCELLED)

        ended = admin_service.end_record(
            record, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None, can_manage_subscriptions=False
        )

        assert ended.valid_until is not None

    def test_end_defaults_to_no_right(
        self, organization: Organization, plan: MembershipSubscriptionPlan, make_record: RecordFactory
    ) -> None:
        record = make_record()
        _sub(organization, plan, record)

        with pytest.raises(SubscriptionAuthorityRequiredError):
            admin_service.end_record(record, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None)

    def test_a_row_created_before_the_record_lock_answers_409_not_a_late_take(
        self, organization: Organization, plan: MembershipSubscriptionPlan, make_record: RecordFactory
    ) -> None:
        record = make_record()
        real = admin_service._lock_after_member_check

        def wrapper(rec: MembershipRecord) -> MembershipRecord:
            _sub(organization, plan, record)  # a creator commits between the subscription lock and the record lock
            return real(rec)

        with patch.object(admin_service, "_lock_after_member_check", side_effect=wrapper):
            with pytest.raises(HttpError) as exc:
                admin_service.end_record(
                    record,
                    reason=MembershipRecord.EndedReason.CANCELLED,
                    valid_until=None,
                    can_manage_subscriptions=False,
                )

        assert exc.value.status_code == 409  # the 409 comes before the authority check
        assert MembershipRecord.objects.get(pk=record.pk).valid_until is None


def test_update_record_answers_409_for_a_subscription_created_before_the_entry_lock(
    organization: Organization, plan: MembershipSubscriptionPlan, make_record: RecordFactory
) -> None:
    """Item 1: ``update_record`` re-reads the account-less rows after the record lock, as ``end_record`` does."""
    record = make_record()
    real = admin_service._lock

    def wrapper(rec: MembershipRecord) -> MembershipRecord:
        _sub(organization, plan, record)  # commits between the subscription lock and the record lock
        return real(rec)

    with patch.object(admin_service, "_lock", side_effect=wrapper):
        with pytest.raises(HttpError) as exc:
            admin_service.update_record(record, {"valid_until": timezone.now()})

    assert exc.value.status_code == 409
    assert MembershipRecord.objects.get(pk=record.pk).valid_until is None


def test_delete_record_takes_one_subscription_lock_for_the_entry_and_the_account(
    organization: Organization,
    plan: MembershipSubscriptionPlan,
    link_tier: MembershipTier,
    make_record: RecordFactory,
    account: RevelUser,
) -> None:
    """Item 2: origin rows and the account's live rows are locked in ONE statement, before member and record."""
    record = make_record(user=account, email=account.email, valid_from=timezone.now() - 5 * DAY)
    OrganizationMember.objects.create(
        organization=organization,
        user=account,
        tier=link_tier,
        status=OrganizationMember.MembershipStatus.CANCELLED,
    )
    _sub(organization, plan, record, account, SubStatus.CANCELLED)
    live = _sub(organization, plan, make_record(full_name="Else", email="else@example.com"), account)

    with CaptureQueriesContext(connection) as ctx:
        admin_service.delete_record(record)

    sub_locks = [
        q["sql"]
        for q in ctx.captured_queries
        if "FOR UPDATE" in q["sql"] and 'FROM "events_membershipsubscription"' in q["sql"]
    ]
    assert len(sub_locks) == 1
    assert_subscription_locked_first(ctx.captured_queries)
    assert not MembershipRecord.objects.filter(pk=record.pk).exists()
    live.refresh_from_db()
    assert live.status == SubStatus.PENDING
