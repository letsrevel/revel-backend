"""Guards for account-less subscriptions (#1874): offline only, grants nothing, notifies nobody."""

import contextlib
import datetime
import re
import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
)
from events.service.subscription import lifecycle as subscription_lifecycle
from events.service.subscription import notifications, payment_edits
from events.service.subscription import plans as subscription_plans
from events.service.subscription.core import InitialPayment, record_payment
from events.tasks import expire_subscriptions_past_grace, send_subscription_renewal_reminders
from events.tasks.subscriptions import expire_unpaid_offline_subscriptions
from events.utils.subscription_periods import REMINDER_DAYS
from notifications.models import Notification

pytestmark = pytest.mark.django_db

Status = MembershipSubscription.SubscriptionStatus


@pytest.fixture
def tier(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Accountless Tier")


@pytest.fixture
def plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    return subscription_plans.create_plan(
        tier, name="Offline monthly", price=Decimal("10.00"), currency="EUR", period_unit="month"
    )


@pytest.fixture
def record(organization: Organization, tier: MembershipTier) -> MembershipRecord:
    return MembershipRecord.objects.create(
        organization=organization,
        user=None,
        full_name="Pat Register",
        email="pat@example.com",
        tier=tier,
        tier_name=tier.name,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
    )


@pytest.fixture
def make_record_other(organization: Organization, tier: MembershipTier) -> MembershipRecord:
    """A second open entry, used as a merge survivor."""
    return MembershipRecord.objects.create(
        organization=organization,
        user=None,
        full_name="Other Entry",
        email="other-entry@example.com",
        tier=tier,
        tier_name=tier.name,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
    )


@pytest.fixture
def make_accountless(
    organization: Organization, plan: MembershipSubscriptionPlan, record: MembershipRecord
) -> t.Callable[..., MembershipSubscription]:
    def _make(status: str = Status.PENDING, **extra: t.Any) -> MembershipSubscription:
        return MembershipSubscription.objects.create(
            user=None, record=record, plan=plan, organization=organization, status=status, **extra
        )

    return _make


@pytest.fixture
def accountless(make_accountless: t.Callable[..., MembershipSubscription]) -> MembershipSubscription:
    return make_accountless()


def _member_count() -> int:
    return OrganizationMember.objects.count()


class TestSignal:
    @pytest.mark.parametrize("status", [Status.ACTIVE, Status.CANCELLED, Status.EXPIRED, Status.PAUSED])
    def test_save_never_touches_a_member(
        self,
        make_accountless: t.Callable[..., MembershipSubscription],
        organization: Organization,
        tier: MembershipTier,
        status: str,
    ) -> None:
        # A member of another person must not be reached through ``user_id IS NULL`` lookups.
        other = RevelUser.objects.create_user(username="other", email="other@example.com", password="x")
        member = OrganizationMember.objects.create(
            organization=organization, user=other, tier=tier, status=OrganizationMember.MembershipStatus.ACTIVE
        )
        before = _member_count()
        sub = make_accountless()
        sub.status = status
        sub.save()
        assert _member_count() == before
        member.refresh_from_db()
        assert member.status == OrganizationMember.MembershipStatus.ACTIVE

    def test_save_does_not_even_look_up_members(
        self, make_accountless: t.Callable[..., MembershipSubscription]
    ) -> None:
        """No member query runs: ``user_id IS NULL`` would otherwise be a lookup of its own."""
        sub = make_accountless(status=Status.ACTIVE)
        with CaptureQueriesContext(connection) as queries:
            sub.save()
        assert not [q for q in queries if "events_organizationmember" in q["sql"]]

    def test_skip_flag_skips_the_sync(
        self, organization: Organization, plan: MembershipSubscriptionPlan, tier: MembershipTier
    ) -> None:
        user = RevelUser.objects.create_user(username="flag", email="flag@example.com", password="x")
        member = OrganizationMember.objects.create(
            organization=organization, user=user, tier=tier, status=OrganizationMember.MembershipStatus.ACTIVE
        )
        sub = MembershipSubscription.objects.create(
            user=user, plan=plan, organization=organization, status=Status.ACTIVE
        )
        now = timezone.now()
        MembershipPayment.objects.create(
            subscription=sub,
            amount=plan.price,
            currency=plan.currency,
            status=MembershipPayment.PaymentStatus.SUCCEEDED,
            period_start=now,
            period_end=now + datetime.timedelta(days=30),
        )  # paid, so a terminal status is mirrored onto the member
        sub.status = Status.CANCELLED
        sub._skip_member_sync = True  # type: ignore[attr-defined]
        sub.save()
        member.refresh_from_db()
        assert member.status == OrganizationMember.MembershipStatus.ACTIVE

        del sub._skip_member_sync  # type: ignore[attr-defined]
        sub.save()
        member.refresh_from_db()
        assert member.status == OrganizationMember.MembershipStatus.CANCELLED


class TestDispatchers:
    def test_none_notifies_anybody(self, accountless: MembershipSubscription) -> None:
        with (
            patch.object(notifications, "notification_requested") as signal,
            patch.object(notifications, "notify_org_staff") as staff,
        ):
            notifications.dispatch_membership_payment_requested(accountless)
            assert notifications.dispatch_membership_offline_joined(accountless) == 0
            notifications._dispatch_renewal_succeeded(accountless)
            notifications._dispatch_payment_failed(accountless, grace_period_end=timezone.now(), is_online=False)
            notifications._dispatch_subscription_expired(accountless)
            notifications.dispatch_unpaid_offline_lapsed(accountless)
            notifications._dispatch_cancellation_confirmed(accountless, immediate=True)
            notifications._dispatch_revival_checkout(accountless, checkout_url="https://x.test")
            notifications._dispatch_price_migration(accountless, old_price=1, new_price=2)
        signal.send.assert_not_called()
        staff.assert_not_called()

    def test_account_owned_row_still_notifies(
        self, plan: MembershipSubscriptionPlan, organization: Organization
    ) -> None:
        user = RevelUser.objects.create_user(username="own", email="own@example.com", password="x")
        sub = MembershipSubscription.objects.create(
            user=user, plan=plan, organization=organization, status=Status.ACTIVE
        )
        with patch.object(notifications, "notification_requested") as signal:
            notifications._dispatch_subscription_expired(sub)
        signal.send.assert_called_once()


class TestPayments:
    def test_first_payment_activates_without_member_or_notification(self, accountless: MembershipSubscription) -> None:
        before = _member_count()
        with patch.object(notifications, "notification_requested") as signal:
            payment = record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        accountless.refresh_from_db()
        assert accountless.status == Status.ACTIVE
        assert accountless.current_period_end is not None
        assert payment.status == MembershipPayment.PaymentStatus.SUCCEEDED
        assert _member_count() == before
        signal.send.assert_not_called()
        assert Notification.objects.count() == 0

    def test_renewal_payment_sends_no_receipt(self, accountless: MembershipSubscription) -> None:
        record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        with patch.object(notifications, "notification_requested") as signal:
            record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        signal.send.assert_not_called()

    def test_void_leaves_members_alone(self, accountless: MembershipSubscription) -> None:
        payment = record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        before = _member_count()
        payment_edits.void_payment(payment, recorded_by=None)
        payment.refresh_from_db()
        accountless.refresh_from_db()
        assert payment.status == MembershipPayment.PaymentStatus.VOIDED
        assert _member_count() == before
        assert accountless.status == Status.PENDING

    def test_cancel_and_uncancel_work(self, accountless: MembershipSubscription) -> None:
        record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        from events.service.subscription import uncancel

        subscription_lifecycle.cancel_subscription(accountless)
        accountless.refresh_from_db()
        assert accountless.cancel_at_period_end is True
        uncancel.uncancel_subscription(accountless, staff=True)
        assert MembershipSubscription.objects.get(pk=accountless.pk).cancel_at_period_end is False
        subscription_lifecycle.cancel_subscription(accountless, immediate=True)
        accountless.refresh_from_db()
        assert accountless.status == Status.CANCELLED

    @pytest.mark.parametrize("ended", ["valid_until", "merged"])
    def test_uncancel_is_refused_once_the_entry_has_ended(
        self,
        accountless: MembershipSubscription,
        record: MembershipRecord,
        make_record_other: MembershipRecord,
        ended: str,
    ) -> None:
        from events.service.subscription import uncancel

        record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        subscription_lifecycle.cancel_subscription(accountless)
        if ended == "valid_until":
            MembershipRecord.objects.filter(pk=record.pk).update(
                valid_until=timezone.now() + datetime.timedelta(days=5)
            )
        else:
            MembershipRecord.objects.filter(pk=record.pk).update(merged_into=make_record_other)

        with pytest.raises(HttpError) as exc:
            uncancel.uncancel_subscription(accountless, staff=True)

        assert exc.value.status_code == 400
        assert MembershipSubscription.objects.get(pk=accountless.pk).cancel_at_period_end is True


class TestCreateSubscriptionLocks:
    def test_the_advisory_lock_precedes_every_row_lock(
        self, plan: MembershipSubscriptionPlan, accountless: MembershipSubscription
    ) -> None:
        """The register-transfer advisory lock (#1950) comes before the first row lock, with or without a transfer."""
        user = RevelUser.objects.create_user(username="locker", email="locker@example.com", password="x")

        with CaptureQueriesContext(connection) as queries:
            subscription_lifecycle.create_subscription(plan, user)

        sqls = [q["sql"] for q in queries]
        advisory = next(i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql)
        row_locks = [i for i, sql in enumerate(sqls) if "FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql]
        assert all(advisory < i for i in row_locks)

    def test_no_account_lock_without_a_live_accountless_subscription(self, plan: MembershipSubscriptionPlan) -> None:
        """Nothing can be moved to the account, so no account lock is held (it would span Stripe calls)."""
        user = RevelUser.objects.create_user(username="nolock", email="nolock@example.com", password="x")

        with CaptureQueriesContext(connection) as queries:
            subscription_lifecycle.create_subscription(plan, user)

        assert not [
            q["sql"] for q in queries if re.search(r'FROM "accounts_reveluser".* FOR (NO KEY )?UPDATE', q["sql"])
        ]


class TestSweepTasks:
    def test_unpaid_sweep_skips_entry_origin_rows_and_still_sweeps_users(
        self,
        accountless: MembershipSubscription,
        plan: MembershipSubscriptionPlan,
        organization: Organization,
    ) -> None:
        user = RevelUser.objects.create_user(username="sweep", email="sweep@example.com", password="x")
        normal = subscription_lifecycle.create_subscription(plan, user)
        with freeze_time(timezone.now() + datetime.timedelta(days=365)):
            cancelled = expire_unpaid_offline_subscriptions()
        accountless.refresh_from_db()
        normal.refresh_from_db()
        assert accountless.status == Status.PENDING
        assert normal.status == Status.CANCELLED
        assert cancelled == 1

    def test_unpaid_sweep_skips_an_entry_origin_row_moved_to_an_account(
        self, accountless: MembershipSubscription, organization: Organization
    ) -> None:
        user = RevelUser.objects.create_user(username="moved", email="moved@example.com", password="x")
        accountless.user = user
        accountless.save()
        with freeze_time(timezone.now() + datetime.timedelta(days=365)):
            assert expire_unpaid_offline_subscriptions() == 0
        accountless.refresh_from_db()
        assert accountless.status == Status.PENDING

    def test_reminders_skip_accountless_rows_and_do_not_stamp(
        self, make_accountless: t.Callable[..., MembershipSubscription]
    ) -> None:
        end = timezone.now() + datetime.timedelta(days=REMINDER_DAYS)
        sub = make_accountless(
            status=Status.ACTIVE, current_period_start=end - datetime.timedelta(days=30), current_period_end=end
        )
        with patch.object(notifications, "notification_requested") as signal:
            result = send_subscription_renewal_reminders()
        assert result["sent"] == 0
        signal.send.assert_not_called()
        sub.refresh_from_db()
        assert sub.renewal_reminded_for is None

    def test_lapse_and_expiry_move_status_only(self, make_accountless: t.Callable[..., MembershipSubscription]) -> None:
        end = datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.timezone.utc)
        sub = make_accountless(
            status=Status.ACTIVE, current_period_start=end - datetime.timedelta(days=30), current_period_end=end
        )
        before = _member_count()
        with freeze_time("2026-05-03 12:00:00"):
            assert expire_subscriptions_past_grace()["past_due"] == 1
        sub.refresh_from_db()
        assert sub.status == Status.PAST_DUE
        with freeze_time("2026-06-30 12:00:00"):
            expire_subscriptions_past_grace()
        sub.refresh_from_db()
        assert sub.status == Status.EXPIRED
        assert _member_count() == before
        assert Notification.objects.count() == 0


class TestRefuseAccountless:
    def _assert_refused(self, call: t.Callable[[], t.Any]) -> None:
        with pytest.raises(HttpError) as exc:
            call()
        assert exc.value.status_code == 400
        assert "without an account" in str(exc.value.message)

    def test_pause_resume_revive_change_plan(
        self, accountless: MembershipSubscription, plan: MembershipSubscriptionPlan, tier: MembershipTier
    ) -> None:
        other = subscription_plans.create_plan(
            tier, name="Other", price=Decimal("5.00"), currency="EUR", period_unit="month"
        )
        self._assert_refused(lambda: subscription_lifecycle.pause_subscription(accountless))
        self._assert_refused(lambda: subscription_lifecycle.resume_subscription(accountless))
        self._assert_refused(lambda: subscription_lifecycle.revive_subscription(accountless))
        self._assert_refused(lambda: subscription_lifecycle.change_plan(accountless, other))
        self._assert_refused(lambda: subscription_lifecycle.staff_change_plan(accountless, other))


# ----------------------------------------------------------------------------- races with an unlink (#1874)


@contextlib.contextmanager
def _before_first_row_lock(action: t.Callable[[], None]) -> t.Iterator[None]:
    """Run ``action`` just before the first ``FOR UPDATE`` statement: another transaction's commit in that gap."""
    done = False

    def wrapper(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
        nonlocal done
        if not done and "FOR UPDATE" in sql:
            done = True
            action()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield


@pytest.fixture
def owned(
    organization: Organization, plan: MembershipSubscriptionPlan, record: MembershipRecord, django_user_model: t.Any
) -> t.Callable[..., MembershipSubscription]:
    """A subscription that moved to an account and keeps the entry as its origin."""
    holder = django_user_model.objects.create_user(username="holder@example.com", email="holder@example.com")

    def _make(status: str = Status.ACTIVE, **extra: t.Any) -> MembershipSubscription:
        return MembershipSubscription.objects.create(
            user=holder, record=record, plan=plan, organization=organization, status=status, **extra
        )

    return _make


def _hand_back(sub: MembershipSubscription) -> None:
    MembershipSubscription.objects.filter(pk=sub.pk).update(user=None)


class TestHandedBackBetweenReadAndLock:
    def test_membership_loss_cleanup_skips_a_row_handed_back_since_the_id_read(
        self, organization: Organization, owned: t.Callable[..., MembershipSubscription]
    ) -> None:
        sub = owned()
        assert sub.user is not None
        with _before_first_row_lock(lambda: _hand_back(sub)):
            cancelled = subscription_lifecycle.cancel_subscriptions_for_membership_loss(sub.user, organization)

        assert cancelled == 0
        assert MembershipSubscription.objects.get(pk=sub.pk).status == Status.ACTIVE

    @pytest.mark.parametrize("action", ["pause", "resume", "revive"])
    def test_pause_resume_revive_refuse_a_row_handed_back_since_the_call_began(
        self, owned: t.Callable[..., MembershipSubscription], action: str
    ) -> None:
        status = {"pause": Status.ACTIVE, "resume": Status.PAUSED, "revive": Status.EXPIRED}[action]
        sub = owned(status=status, expired_at=timezone.now())
        stale = MembershipSubscription.objects.get(pk=sub.pk)  # still shows the account
        assert stale.user is not None
        holder = stale.user
        _hand_back(sub)
        call = getattr(subscription_lifecycle, f"{action}_subscription")
        kwargs: dict[str, t.Any] = (
            {"initial_payment": InitialPayment(Decimal("10.00"), "EUR", recorded_by=holder)}
            if action == "revive"
            else {}
        )

        with pytest.raises(HttpError) as exc:
            call(stale, **kwargs)

        assert exc.value.status_code == 400
        assert "without an account" in str(exc.value.message)
        assert MembershipSubscription.objects.get(pk=sub.pk).status == status

    def test_uncancel_reads_the_entry_after_the_lock(self, accountless: MembershipSubscription) -> None:
        """The locked query must not join the register table: a join keeps the pre-lock snapshot of the entry."""
        from events.service.subscription import uncancel

        record_payment(accountless, amount=Decimal("10.00"), currency="EUR", recorded_by=None)
        subscription_lifecycle.cancel_subscription(accountless)

        with CaptureQueriesContext(connection) as ctx:
            uncancel.uncancel_subscription(accountless, staff=True)

        locked = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        assert locked
        assert all("events_membershiprecord" not in sql for sql in locked)

    def test_uncancel_of_a_row_that_left_the_caller_is_404(
        self, owned: t.Callable[..., MembershipSubscription]
    ) -> None:
        from events.service.subscription import uncancel

        sub = owned(current_period_end=timezone.now() + datetime.timedelta(days=5), cancel_at_period_end=True)
        stale = MembershipSubscription.objects.get(pk=sub.pk)
        holder_id = stale.user_id
        _hand_back(sub)

        with pytest.raises(HttpError) as exc:
            uncancel.uncancel_subscription(stale, expected_user_id=holder_id)

        assert exc.value.status_code == 404
        assert MembershipSubscription.objects.get(pk=sub.pk).cancel_at_period_end is True

    def test_uncancel_still_works_for_the_owner(self, owned: t.Callable[..., MembershipSubscription]) -> None:
        from events.service.subscription import uncancel

        sub = owned(current_period_end=timezone.now() + datetime.timedelta(days=5), cancel_at_period_end=True)

        uncancel.uncancel_subscription(sub, expected_user_id=sub.user_id)

        assert MembershipSubscription.objects.get(pk=sub.pk).cancel_at_period_end is False

    def test_reminder_is_not_sent_for_a_row_handed_back_after_the_snapshot(
        self, owned: t.Callable[..., MembershipSubscription]
    ) -> None:
        end = timezone.now() + datetime.timedelta(days=REMINDER_DAYS)
        sub = owned(current_period_start=end - datetime.timedelta(days=30), current_period_end=end)
        real_context = notifications._common_subscription_context

        def hand_back_then_context(row: MembershipSubscription) -> t.Any:
            _hand_back(sub)  # an unlink commits after the task read its rows
            return real_context(row)

        with patch.object(notifications, "_common_subscription_context", side_effect=hand_back_then_context):
            result = send_subscription_renewal_reminders()

        assert result["sent"] == 0
        assert Notification.objects.count() == 0
        assert MembershipSubscription.objects.get(pk=sub.pk).renewal_reminded_for is None

    def test_reminder_is_enqueued_before_the_stamp_is_written(
        self, owned: t.Callable[..., MembershipSubscription]
    ) -> None:
        """Send, then stamp: a crash between the two sends twice, never loses the reminder."""
        end = timezone.now() + datetime.timedelta(days=REMINDER_DAYS)
        sub = owned(current_period_start=end - datetime.timedelta(days=30), current_period_end=end)
        stamp_at_send: list[t.Any] = []

        def record_stamp(*args: t.Any, **kwargs: t.Any) -> None:
            stamp_at_send.append(MembershipSubscription.objects.get(pk=sub.pk).renewal_reminded_for)

        with patch("notifications.signals.notification_requested.send", side_effect=record_stamp):
            result = send_subscription_renewal_reminders()

        assert result["sent"] == 1
        assert stamp_at_send == [None]
        assert MembershipSubscription.objects.get(pk=sub.pk).renewal_reminded_for == end

    def test_reminder_is_checked_and_sent_while_the_row_is_locked(
        self, owned: t.Callable[..., MembershipSubscription]
    ) -> None:
        """A hand-back holds the row lock, so the owner cannot change between the check and the send."""
        end = timezone.now() + datetime.timedelta(days=REMINDER_DAYS)
        sub = owned(current_period_start=end - datetime.timedelta(days=30), current_period_end=end)
        seen: dict[str, t.Any] = {}

        def at_send(*args: t.Any, **kwargs: t.Any) -> None:
            seen["locked_before_send"] = any(
                "FOR UPDATE" in q["sql"] and 'FROM "events_membershipsubscription"' in q["sql"]
                for q in ctx.captured_queries
            )
            seen["in_savepoint"] = len(connection.savepoint_ids) > 0

        with CaptureQueriesContext(connection) as ctx:
            with patch("notifications.signals.notification_requested.send", side_effect=at_send):
                result = send_subscription_renewal_reminders()

        assert result["sent"] == 1
        assert seen == {"locked_before_send": True, "in_savepoint": True}
        assert MembershipSubscription.objects.get(pk=sub.pk).renewal_reminded_for == end

    def test_cancel_of_a_row_that_left_the_caller_is_404(self, owned: t.Callable[..., MembershipSubscription]) -> None:
        sub = owned(current_period_end=timezone.now() + datetime.timedelta(days=5))
        stale = MembershipSubscription.objects.get(pk=sub.pk)
        holder_id = stale.user_id
        _hand_back(sub)

        with pytest.raises(HttpError) as exc:
            subscription_lifecycle.cancel_subscription(stale, expected_user_id=holder_id)

        assert exc.value.status_code == 404
        row = MembershipSubscription.objects.get(pk=sub.pk)
        assert row.status == Status.ACTIVE and row.cancel_at_period_end is False

    def test_cancel_still_works_for_the_owner(self, owned: t.Callable[..., MembershipSubscription]) -> None:
        sub = owned(current_period_end=timezone.now() + datetime.timedelta(days=5))

        subscription_lifecycle.cancel_subscription(sub, expected_user_id=sub.user_id)

        assert MembershipSubscription.objects.get(pk=sub.pk).cancel_at_period_end is True
