"""Subscriptions that belong to a register entry without an account: link, merge, unlink, end, delete (#1874)."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import MembershipApprovalRefusalCode, MembershipApprovalRefusedError
from events.models import (
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
)
from events.service import member_register_admin_service, member_register_subscriptions
from events.service.member_register_linking import LinkOutcome, link_record
from events.service.member_register_reconciliation import merge_records, unlink_record
from events.service.subscription.core import record_payment

from .conftest import RecordFactory

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
SubStatus = MembershipSubscription.SubscriptionStatus
DAY = timedelta(days=1)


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
def make_sub(organization: Organization, plan: MembershipSubscriptionPlan) -> t.Callable[..., MembershipSubscription]:
    """Create a subscription (account-less on ``record`` by default)."""

    def _make(
        record: MembershipRecord | None = None, status: str = SubStatus.PENDING, **extra: t.Any
    ) -> MembershipSubscription:
        fields: dict[str, t.Any] = {"plan": plan, "organization": organization, "status": status, "record": record}
        fields.update(extra)
        return MembershipSubscription.objects.create(**fields)

    return _make


def _pay(sub: MembershipSubscription, status: str = MembershipPayment.PaymentStatus.SUCCEEDED) -> MembershipPayment:
    now = timezone.now()
    return MembershipPayment.objects.create(
        subscription=sub,
        amount=Decimal("10"),
        currency="EUR",
        status=status,
        period_start=now - DAY,
        period_end=now + 30 * DAY,
        occurred_at=now - DAY,
    )


@pytest.fixture
def account(django_user_model: type[RevelUser]) -> RevelUser:
    """A verified account whose email matches no register entry."""
    return django_user_model.objects.create_user(
        username="acct@example.com", email="acct@example.com", password="pw", email_verified=True
    )


# --------------------------------------------------------------------------------------- link


class TestLink:
    def test_claim_moves_subscription_and_payments(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
        link_tier: MembershipTier,
    ) -> None:
        record = make_record(invite_token="tok")
        sub = make_sub(record, status=SubStatus.ACTIVE)
        payment = _pay(sub)

        result = link_record(record, claimant, token="tok")

        assert result.outcome == LinkOutcome.LINKED
        sub.refresh_from_db()
        assert sub.user_id == claimant.pk
        assert sub.record_id == record.pk  # origin pointer is kept
        assert sub.held_member is False
        assert MembershipPayment.objects.get(pk=payment.pk).subscription_id == sub.pk
        member = OrganizationMember.objects.get(organization=organization, user=claimant)
        assert member.status == Status.ACTIVE
        assert member.tier_id == link_tier.pk
        # simple-history recorded the owner change
        assert sub.history.filter(user_id=claimant.pk).exists()

    def test_moved_terminal_paid_row_does_not_cancel_the_member(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        """A CANCELLED row would make the subscription signal cancel the member the link just activated."""
        record = make_record(invite_token="tok")
        sub = make_sub(record, status=SubStatus.CANCELLED, cancelled_at=timezone.now())
        _pay(sub)

        link_record(record, claimant, token="tok")

        sub.refresh_from_db()
        assert sub.user_id == claimant.pk
        assert OrganizationMember.objects.get(organization=organization, user=claimant).status == Status.ACTIVE

    def test_collision_is_duplicate_and_nothing_moves(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
        plan: MembershipSubscriptionPlan,
    ) -> None:
        record = make_record(invite_token="tok")
        entry_sub = make_sub(record)
        own_sub = make_sub(None, user=claimant)

        result = link_record(record, claimant, token="tok")

        assert result.outcome == LinkOutcome.DUPLICATE
        entry_sub.refresh_from_db()
        own_sub.refresh_from_db()
        assert entry_sub.user_id is None and entry_sub.record_id == record.pk
        assert own_sub.user_id == claimant.pk
        record.refresh_from_db()
        assert record.user_id is None and record.duplicate_claimant_id == claimant.pk

    def test_terminal_account_sub_does_not_collide(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok")
        entry_sub = make_sub(record)
        make_sub(None, user=claimant, status=SubStatus.EXPIRED)

        assert link_record(record, claimant, token="tok").outcome == LinkOutcome.LINKED
        entry_sub.refresh_from_db()
        assert entry_sub.user_id == claimant.pk

    def test_adopt_skips_entries_owning_subscriptions(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        link_tier: MembershipTier,
        django_user_model: type[RevelUser],
    ) -> None:
        user = django_user_model.objects.create_user(
            username="pat@example.com", email="pat@example.com", password="pw", email_verified=True
        )
        with_sub = make_record(email="pat@example.com", valid_from=timezone.now() - 5 * DAY)
        make_sub(with_sub)

        # Creating the access row runs the register mirror, which calls ``adopt_unlinked_record``.
        OrganizationMember.objects.create(organization=organization, user=user, tier=link_tier)

        with_sub.refresh_from_db()
        assert with_sub.user_id is None
        own = MembershipRecord.objects.open().get(organization=organization, user=user)
        assert own.pk != with_sub.pk

    def test_adopt_still_adopts_an_entry_without_subscriptions(
        self,
        organization: Organization,
        make_record: RecordFactory,
        link_tier: MembershipTier,
        django_user_model: type[RevelUser],
    ) -> None:
        user = django_user_model.objects.create_user(
            username="pat@example.com", email="pat@example.com", password="pw", email_verified=True
        )
        plain = make_record(email="pat@example.com", valid_from=timezone.now() - 2 * DAY)

        OrganizationMember.objects.create(organization=organization, user=user, tier=link_tier)

        plain.refresh_from_db()
        assert plain.user_id == user.pk

    def test_applicant_approval_link_moves_subscription(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
    ) -> None:
        from events.service.organization_service.membership import _link_register_entry_to_applicant

        record = make_record()
        sub = make_sub(record)
        request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)

        _link_register_entry_to_applicant(record, request, can_manage_subscriptions=True)

        sub.refresh_from_db()
        assert sub.user_id == account.pk and sub.record_id == record.pk
        record.refresh_from_db()
        assert record.user_id == account.pk

    def test_applicant_approval_collision_is_refused(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
    ) -> None:
        from events.service.organization_service.membership import _link_register_entry_to_applicant

        record = make_record()
        sub = make_sub(record)
        make_sub(None, user=account)
        request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)

        with pytest.raises(MembershipApprovalRefusedError) as exc:
            _link_register_entry_to_applicant(record, request, can_manage_subscriptions=True)

        assert exc.value.code == MembershipApprovalRefusalCode.APPLICANT_HAS_ENTRY
        sub.refresh_from_db()
        assert sub.user_id is None

    def test_applicant_approval_on_another_tier_than_the_subscription_is_refused(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
    ) -> None:
        from events.service.organization_service.membership import _link_register_entry_to_applicant

        record = make_record()
        sub = make_sub(record)
        other_tier = MembershipTier.objects.create(organization=organization, name="Other Approval Tier")
        request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)

        with pytest.raises(MembershipApprovalRefusedError) as exc:
            _link_register_entry_to_applicant(record, request, other_tier, can_manage_subscriptions=True)

        assert exc.value.code == MembershipApprovalRefusalCode.LINK_UNAVAILABLE
        sub.refresh_from_db()
        assert sub.user_id is None
        assert MembershipRecord.objects.get(pk=record.pk).user_id is None

    def test_first_payment_after_link_is_the_normal_flow(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        plan: MembershipSubscriptionPlan,
        claimant: RevelUser,
        link_tier: MembershipTier,
    ) -> None:
        record = make_record(invite_token="tok")
        sub = make_sub(record)  # never paid
        link_record(record, claimant, token="tok")

        record_payment(sub, amount=plan.price, currency=plan.currency, recorded_by=None)

        sub.refresh_from_db()
        member = OrganizationMember.objects.get(organization=organization, user=claimant)
        assert sub.status == SubStatus.ACTIVE
        assert member.status == Status.ACTIVE
        assert member.tier_id == plan.tier_id


# --------------------------------------------------------------------------------------- merge


class TestMerge:
    @pytest.fixture
    def survivor(
        self, organization: Organization, account: RevelUser, link_tier: MembershipTier, make_record: RecordFactory
    ) -> MembershipRecord:
        record = make_record(user=account, full_name="Survivor", email="acct@example.com")
        OrganizationMember.objects.create(organization=organization, user=account, tier=link_tier, status=Status.ACTIVE)
        return record

    def test_into_linked_survivor_moves_to_its_account(
        self,
        survivor: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = make_sub(absorbed, status=SubStatus.ACTIVE)

        merge_records(survivor, absorbed, can_manage_subscriptions=True)

        sub.refresh_from_db()
        assert sub.user_id == account.pk and sub.record_id == absorbed.pk

    def test_into_linked_survivor_collision_is_400(
        self,
        survivor: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = make_sub(absorbed)
        make_sub(None, user=account)

        with pytest.raises(HttpError) as exc:
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

        assert exc.value.status_code == 400
        sub.refresh_from_db()
        assert sub.user_id is None
        assert MembershipRecord.objects.get(pk=absorbed.pk).merged_into_id is None

    def test_into_accountless_survivor_repoints(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        survivor = make_record(full_name="Survivor", email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = make_sub(absorbed)

        merge_records(survivor, absorbed, can_manage_subscriptions=True)

        sub.refresh_from_db()
        assert sub.user_id is None and sub.record_id == survivor.pk

    def test_into_accountless_survivor_both_live_is_400(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        survivor = make_record(full_name="Survivor", email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        make_sub(survivor)
        sub = make_sub(absorbed)

        with pytest.raises(HttpError) as exc:
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

        assert exc.value.status_code == 400
        sub.refresh_from_db()
        assert sub.record_id == absorbed.pk

    def test_one_locking_statement_covers_both_entries(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        """merge(A, B) and merge(B, A) lock the subscriptions in one pk-ordered statement, never in two."""
        survivor = make_record(full_name="Survivor", email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        make_sub(survivor, status=SubStatus.CANCELLED)
        make_sub(absorbed, status=SubStatus.CANCELLED)

        with CaptureQueriesContext(connection) as ctx:
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

        sub_locks = [
            q["sql"]
            for q in ctx.captured_queries
            if "FOR UPDATE" in q["sql"] and 'FROM "events_membershipsubscription"' in q["sql"]
        ]
        assert len(sub_locks) == 1

    def test_subscription_created_before_the_record_lock_is_seen(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        """A creator that commits between the first lock and the record lock makes the merge answer 409."""
        from events.service import member_register_reconciliation as reconciliation

        survivor = make_record(full_name="Survivor", email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        make_sub(survivor)
        real_lock = reconciliation._lock_records

        def lock_after_creator(*pks: t.Any) -> t.Any:
            make_sub(absorbed)  # the creator's insert commits just before the merge gets the record lock
            return real_lock(*pks)

        with patch.object(reconciliation, "_lock_records", side_effect=lock_after_creator):
            with pytest.raises(HttpError) as exc:
                merge_records(survivor, absorbed, can_manage_subscriptions=True)

        assert exc.value.status_code == 409  # the new row was not locked: retry
        assert MembershipRecord.objects.get(pk=absorbed.pk).merged_into_id is None

    def test_into_linked_survivor_locks_the_account_before_the_subscriptions(
        self,
        survivor: MembershipRecord,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        """user -> subscription: a subscribe for the survivor's account holds that row while it inserts."""
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        make_sub(absorbed, status=SubStatus.ACTIVE)

        with CaptureQueriesContext(connection) as ctx:
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

        locks = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"] or "FOR UPDATE" in q["sql"]]
        assert 'FROM "accounts_reveluser"' in locks[0] and "FOR NO KEY UPDATE" in locks[0]
        assert any('FROM "events_membershipsubscription"' in sql for sql in locks[1:])

    @pytest.mark.parametrize("linked", [True, False])
    def test_survivor_on_another_tier_is_400(
        self,
        organization: Organization,
        account: RevelUser,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        linked: bool,
    ) -> None:
        other_tier = MembershipTier.objects.create(organization=organization, name="Other Tier")
        if linked:
            survivor = make_record(user=account, tier=other_tier, tier_name=other_tier.name, email="acct@example.com")
        else:
            survivor = make_record(tier=other_tier, tier_name=other_tier.name, email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = make_sub(absorbed)

        with pytest.raises(HttpError) as exc:
            merge_records(survivor, absorbed, can_manage_subscriptions=True)

        assert exc.value.status_code == 400
        sub.refresh_from_db()
        assert sub.user_id is None and sub.record_id == absorbed.pk
        assert MembershipRecord.objects.get(pk=absorbed.pk).merged_into_id is None


# --------------------------------------------------------------------------------------- unlink


class TestLateSubscription:
    """A row that committed between the first lock and the record lock is never locked late (deadlock): 409/refusal."""

    def test_claim_link_answers_409_and_moves_nothing(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok")
        first = make_sub(record, status=SubStatus.CANCELLED)  # in the first lock: it must stay on the entry
        real = MembershipRecord.objects.select_for_update

        def creator_commits_before_record_lock(*args: t.Any, **kwargs: t.Any) -> t.Any:
            make_sub(record)
            return real(*args, **kwargs)

        with patch.object(
            MembershipRecord.objects, "select_for_update", side_effect=creator_commits_before_record_lock
        ):
            with pytest.raises(HttpError) as exc:
                link_record(record, claimant, token="tok")

        assert exc.value.status_code == 409
        first.refresh_from_db()
        assert first.user_id is None
        record.refresh_from_db()
        assert record.user_id is None

    def test_automatic_link_is_a_no_op(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(email=claimant.email)
        real = MembershipRecord.objects.select_for_update

        def creator_commits_before_record_lock(*args: t.Any, **kwargs: t.Any) -> t.Any:
            make_sub(record)
            return real(*args, **kwargs)

        with patch.object(
            MembershipRecord.objects, "select_for_update", side_effect=creator_commits_before_record_lock
        ):
            result = link_record(
                record,
                claimant,
                require_verified_email=True,
                via=MembershipRecord.LinkMethod.AUTO_EMAIL,
            )

        assert result.outcome == LinkOutcome.ALREADY_LINKED
        record.refresh_from_db()
        assert record.user_id is None

    def test_approval_is_refused_and_moves_nothing(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
    ) -> None:
        from events.service.organization_service.membership import _link_register_entry_to_applicant

        record = make_record()
        first = make_sub(record, status=SubStatus.CANCELLED)  # in the first lock: it must stay on the entry
        request = OrganizationMembershipRequest.objects.create(organization=organization, user=account)
        real = MembershipRecord.objects.select_for_update

        def creator_commits_before_record_lock(*args: t.Any, **kwargs: t.Any) -> t.Any:
            make_sub(record)
            return real(*args, **kwargs)

        with patch.object(
            MembershipRecord.objects,
            "select_for_update",
            side_effect=creator_commits_before_record_lock,
        ):
            with pytest.raises(MembershipApprovalRefusedError) as exc:
                _link_register_entry_to_applicant(record, request, can_manage_subscriptions=True)

        assert exc.value.code == MembershipApprovalRefusalCode.LINK_UNAVAILABLE
        first.refresh_from_db()
        assert first.user_id is None
        record.refresh_from_db()
        assert record.user_id is None


class TestOwnerChangeResetsReminderStamp:
    def test_handed_back_row_linked_to_another_account_is_not_stamped(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok")
        stamp = timezone.now() + 5 * DAY
        sub = make_sub(record, status=SubStatus.ACTIVE, user=account, renewal_reminded_for=stamp)

        member_register_subscriptions.hand_back_to_record(record, account.pk, can_manage_subscriptions=True)
        sub.refresh_from_db()
        assert sub.user_id is None and sub.renewal_reminded_for == stamp

        link_record(record, claimant, token="tok")

        sub.refresh_from_db()
        assert sub.user_id == claimant.pk
        assert sub.renewal_reminded_for is None

    def test_relink_to_the_same_account_keeps_the_stamp(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        account: RevelUser,
    ) -> None:
        """An unlink and a re-link to the same account must not remind that account twice for one period."""
        record = make_record(invite_token="tok")
        stamp = timezone.now() + 5 * DAY
        sub = make_sub(record, status=SubStatus.ACTIVE, user=account, renewal_reminded_for=stamp)

        member_register_subscriptions.hand_back_to_record(record, account.pk, can_manage_subscriptions=True)
        member_register_subscriptions.transfer_to_account(
            MembershipRecord.objects.get(pk=record.pk), account, [MembershipSubscription.objects.get(pk=sub.pk)]
        )

        sub.refresh_from_db()
        assert sub.user_id == account.pk
        assert sub.renewal_reminded_for == stamp


class TestUnlink:
    def test_hands_back_live_and_terminal_and_member_cancel_spares_them(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok")
        old = make_sub(record, status=SubStatus.EXPIRED)
        live = make_sub(record)
        link_record(record, claimant, token="tok")
        assert MembershipSubscription.objects.filter(user=claimant).count() == 2

        unlink_record(MembershipRecord.objects.get(pk=record.pk), can_manage_subscriptions=True)

        old.refresh_from_db()
        live.refresh_from_db()
        assert old.user_id is None and old.record_id == record.pk
        assert live.user_id is None and live.record_id == record.pk
        assert live.status == SubStatus.PENDING  # the member cancel did not see it
        assert OrganizationMember.objects.get(organization=organization, user=claimant).status == Status.CANCELLED

    def test_keeps_subscription_that_did_not_come_from_the_entry(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok")
        link_record(record, claimant, token="tok")
        own = make_sub(None, user=claimant, status=SubStatus.ACTIVE)

        unlink_record(MembershipRecord.objects.get(pk=record.pk), can_manage_subscriptions=True)

        own.refresh_from_db()
        assert own.user_id == claimant.pk
        assert own.status == SubStatus.CANCELLED  # the normal member cancel still applies to it

    def test_merged_branch_locks_by_record_id(self, make_record: RecordFactory) -> None:
        survivor = make_record(full_name="Survivor", email="s@example.com")
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        merge_records(survivor, absorbed, can_manage_subscriptions=True)

        with patch.object(
            member_register_subscriptions,
            "lock_record_subscriptions",
            wraps=member_register_subscriptions.lock_record_subscriptions,
        ) as lock:
            unlink_record(MembershipRecord.objects.get(pk=absorbed.pk), can_manage_subscriptions=True)

        lock.assert_called_once_with(absorbed.pk, None)

    def test_unmerge_from_a_linked_survivor_hands_the_subscriptions_back(
        self,
        organization: Organization,
        account: RevelUser,
        link_tier: MembershipTier,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        survivor = make_record(user=account, full_name="Survivor", email="acct@example.com")
        OrganizationMember.objects.create(organization=organization, user=account, tier=link_tier, status=Status.ACTIVE)
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        old = make_sub(absorbed, status=SubStatus.EXPIRED)
        live = make_sub(absorbed)
        merge_records(survivor, absorbed, can_manage_subscriptions=True)
        assert MembershipSubscription.objects.filter(user=account).count() == 2

        with patch.object(
            member_register_subscriptions,
            "lock_record_subscriptions",
            wraps=member_register_subscriptions.lock_record_subscriptions,
        ) as lock:
            unlink_record(MembershipRecord.objects.get(pk=absorbed.pk), can_manage_subscriptions=True)

        lock.assert_called_once_with(absorbed.pk, account.pk)
        for sub in (old, live):
            sub.refresh_from_db()
            assert sub.user_id is None and sub.record_id == absorbed.pk
        assert OrganizationMember.objects.get(organization=organization, user=account).status == Status.ACTIVE


class TestUnlinkLinkedSurvivor:
    """Unlinking a linked survivor gives it the subscriptions that merges moved to its account."""

    @pytest.fixture
    def survivor(
        self, organization: Organization, account: RevelUser, link_tier: MembershipTier, make_record: RecordFactory
    ) -> MembershipRecord:
        record = make_record(user=account, full_name="Survivor", email="acct@example.com")
        OrganizationMember.objects.create(organization=organization, user=account, tier=link_tier, status=Status.ACTIVE)
        return record

    def test_absorbed_entry_subscription_goes_to_the_survivor(
        self,
        survivor: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        sub = make_sub(absorbed, status=SubStatus.ACTIVE)
        payment = _pay(sub)
        merge_records(survivor, absorbed, can_manage_subscriptions=True)
        sub.refresh_from_db()
        assert sub.user_id == account.pk and sub.record_id == absorbed.pk

        unlink_record(MembershipRecord.objects.get(pk=survivor.pk), can_manage_subscriptions=True)

        sub = MembershipSubscription.objects.get(pk=sub.pk)
        assert sub.user_id is None and sub.record_id == survivor.pk
        assert sub.status == SubStatus.ACTIVE  # the member cancel did not see it
        assert list(sub.payments.values_list("pk", flat=True)) == [payment.pk]
        payment.refresh_from_db()
        assert payment.status == MembershipPayment.PaymentStatus.SUCCEEDED

    def test_two_live_subscriptions_on_the_survivor_is_409(
        self,
        survivor: MembershipRecord,
        account: RevelUser,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        absorbed = make_record(full_name="Dup", email="dup@example.com")
        absorbed_sub = make_sub(absorbed, status=SubStatus.ACTIVE)
        merge_records(survivor, absorbed, can_manage_subscriptions=True)
        # Not reachable through the services (a link refuses the collision); forced to prove the guard.
        make_sub(survivor, status=SubStatus.ACTIVE)

        with pytest.raises(HttpError) as exc:
            unlink_record(MembershipRecord.objects.get(pk=survivor.pk), can_manage_subscriptions=True)

        assert exc.value.status_code == 409
        absorbed_sub.refresh_from_db()
        assert absorbed_sub.user_id == account.pk  # the 409 rolled everything back


# --------------------------------------------------------------------------------------- end / update / delete


class TestEndAndEdit:
    def test_end_now_cancels_the_live_subscription(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record()
        sub = make_sub(record, status=SubStatus.ACTIVE, current_period_end=timezone.now() + 10 * DAY)

        member_register_admin_service.end_record(
            record, reason=MembershipRecord.EndedReason.CANCELLED, valid_until=None, can_manage_subscriptions=True
        )

        sub.refresh_from_db()
        assert sub.status == SubStatus.CANCELLED

    def test_end_in_the_future_schedules_the_cancel(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record()
        sub = make_sub(
            record,
            status=SubStatus.ACTIVE,
            current_period_start=timezone.now() - DAY,
            current_period_end=timezone.now() + 10 * DAY,
        )

        member_register_admin_service.end_record(
            record,
            reason=MembershipRecord.EndedReason.CANCELLED,
            valid_until=timezone.now() + 5 * DAY,
            can_manage_subscriptions=True,
        )

        sub.refresh_from_db()
        assert sub.status == SubStatus.ACTIVE and sub.cancel_at_period_end is True

    def test_update_valid_until_cancels_the_live_subscription(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record(valid_from=timezone.now() - 10 * DAY)
        sub = make_sub(record)

        member_register_admin_service.update_record(
            record, {"valid_until": timezone.now()}, can_manage_subscriptions=True
        )

        sub.refresh_from_db()
        assert sub.status == SubStatus.CANCELLED

    def test_tier_edit_with_live_subscription_is_409(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        other = MembershipTier.objects.create(organization=organization, name="Other")
        record = make_record()
        make_sub(record)

        with pytest.raises(HttpError) as exc:
            member_register_admin_service.update_record(record, {"tier_id": other.pk})

        assert exc.value.status_code == 409

    def test_tier_edit_without_live_subscription_is_allowed(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
    ) -> None:
        other = MembershipTier.objects.create(organization=organization, name="Other")
        record = make_record()
        make_sub(record, status=SubStatus.CANCELLED)

        member_register_admin_service.update_record(record, {"tier_id": other.pk})

        record.refresh_from_db()
        assert record.tier_id == other.pk


class TestDelete:
    @pytest.mark.parametrize(
        "status", [MembershipPayment.PaymentStatus.SUCCEEDED, MembershipPayment.PaymentStatus.VOIDED]
    )
    def test_payment_blocks_the_delete(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription], status: str
    ) -> None:
        record = make_record()
        sub = make_sub(record, status=SubStatus.CANCELLED)
        _pay(sub, status=status)

        with pytest.raises(HttpError) as exc:
            member_register_admin_service.delete_record(record)

        assert exc.value.status_code == 409
        assert MembershipRecord.objects.filter(pk=record.pk).exists()
        assert MembershipSubscription.objects.filter(pk=sub.pk).exists()

    def test_subscription_without_payments_is_deleted_with_the_entry(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record()
        sub = make_sub(record)

        member_register_admin_service.delete_record(record)

        assert not MembershipRecord.objects.filter(pk=record.pk).exists()
        assert not MembershipSubscription.objects.filter(pk=sub.pk).exists()

    def test_moved_subscription_is_detached_and_kept(
        self,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        record = make_record(invite_token="tok", valid_from=timezone.now() - 10 * DAY)
        sub = make_sub(record, status=SubStatus.ACTIVE)
        payment = _pay(sub)
        link_record(record, claimant, token="tok")
        # Close the linked entry without cancelling the member: the entry is no longer an open live one.
        MembershipRecord.objects.filter(pk=record.pk).update(valid_until=timezone.now(), ended_reason="cancelled")
        OrganizationMember.objects.filter(user=claimant).update(status=Status.CANCELLED)

        member_register_admin_service.delete_record(MembershipRecord.objects.get(pk=record.pk))

        sub.refresh_from_db()
        assert sub.user_id == claimant.pk and sub.record_id is None
        assert MembershipPayment.objects.filter(pk=payment.pk).exists()

    def test_detach_does_not_cancel_a_member_backed_by_another_entry(
        self,
        organization: Organization,
        make_record: RecordFactory,
        make_sub: t.Callable[..., MembershipSubscription],
        claimant: RevelUser,
    ) -> None:
        """The detach save must not run the member sync: a paid CANCELLED row would cancel the ACTIVE member."""
        record = make_record(invite_token="tok", valid_from=timezone.now() - 10 * DAY)
        sub = make_sub(record, status=SubStatus.CANCELLED, cancelled_at=timezone.now())
        _pay(sub)
        link_record(record, claimant, token="tok")
        MembershipRecord.objects.filter(pk=record.pk).update(valid_until=timezone.now(), ended_reason="cancelled")
        make_record(user=claimant, full_name="Second", email="second@example.com")  # keeps the member ACTIVE
        assert OrganizationMember.objects.get(organization=organization, user=claimant).status == Status.ACTIVE

        member_register_admin_service.delete_record(MembershipRecord.objects.get(pk=record.pk))

        sub.refresh_from_db()
        assert sub.record_id is None
        assert OrganizationMember.objects.get(organization=organization, user=claimant).status == Status.ACTIVE


# --------------------------------------------------------------------------------------- erasure


def test_erasure_hands_the_subscription_back_to_the_entry(
    make_record: RecordFactory,
    make_sub: t.Callable[..., MembershipSubscription],
    claimant: RevelUser,
) -> None:
    from accounts.tasks.gdpr import delete_user_account

    record = make_record(invite_token="tok")
    sub = make_sub(record, status=SubStatus.ACTIVE)
    payment = _pay(sub)
    link_record(record, claimant, token="tok")

    delete_user_account(str(claimant.pk), force_full_delete=True)

    assert not RevelUser.objects.filter(pk=claimant.pk).exists()
    sub.refresh_from_db()
    assert sub.user_id is None and sub.record_id == record.pk
    assert MembershipPayment.objects.get(pk=payment.pk).subscription_id == sub.pk
    record.refresh_from_db()
    assert record.user_id is None  # SET_NULL: the entry is an account-less one again


# --------------------------------------------------------------------------------------- admin


class TestAdminReadonly:
    def _readonly(self, record: MembershipRecord) -> list[str]:
        from django.contrib import admin
        from django.test import RequestFactory

        from events.admin.membership_record import MembershipRecordAdmin

        model_admin = MembershipRecordAdmin(MembershipRecord, admin.site)
        return list(model_admin.get_readonly_fields(RequestFactory().get("/"), record))

    def test_live_accountless_subscription_locks_tier_and_end_fields(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record()
        make_sub(record)

        readonly = self._readonly(record)

        assert {"organization", "tier", "valid_until", "ended_reason", "kind", "merged_into", "user"} <= set(readonly)

    def test_without_a_live_subscription_the_fields_stay_editable(
        self, make_record: RecordFactory, make_sub: t.Callable[..., MembershipSubscription]
    ) -> None:
        record = make_record()
        make_sub(record, status=SubStatus.CANCELLED)

        readonly = self._readonly(record)

        assert not {"organization", "tier", "valid_until", "ended_reason", "kind", "merged_into"} & set(readonly)
