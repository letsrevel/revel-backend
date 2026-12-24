"""An account deletion that the database aborts is tried again, and the second try finishes it.

Eager Celery runs a retry only when eager tasks do not propagate (``task_eager_propagates`` off): with it
on, the ``Retry`` exception leaves the call and no second try runs. The tests turn it off.

``transaction=True``: the deletion runs after the commit of the request, and a try that fails must really
roll back.
"""

import dataclasses
import typing as t
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, call, patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import OperationalError
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from accounts.exceptions import ReferralPayoutInFlightError
from accounts.models import (
    EmailVerificationReminderTracking,
    Referral,
    ReferralCode,
    ReferralPayout,
    ReferralPayoutStatement,
    RevelUser,
    UserBillingProfile,
)
from accounts.service import account_erasure, gdpr
from accounts.service.account_tokens import create_deletion_token
from accounts.service.referral_cleanup import cleanup_referral_data
from accounts.tasks import gdpr as gdpr_tasks
from accounts.tasks.verification_reminders import delete_old_inactive_accounts
from common.models import SiteSettings
from conftest import RevelUserFactory
from events.models import (
    Event,
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    Payment,
    PlatformFeeRecord,
    Ticket,
)
from events.tests.test_account_erasure.conftest import HOLDER_EMAIL, make_payment, make_ticket
from revel.celery import app as celery_app

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("media_root")]

Factory = t.Callable[[timedelta], Event]

_UPCOMING = -timedelta(days=5)


@pytest.fixture(autouse=True)
def eager_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let an eager ``self.retry`` run the next try."""
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)


@pytest.fixture(autouse=True)
def stripe_cancel() -> t.Iterator[MagicMock]:
    """Fake Stripe and PDF rendering."""
    with patch("common.service.invoice_utils.HTML") as html, patch("stripe.Subscription.cancel") as cancel:
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield cancel


@dataclasses.dataclass
class Tries:
    """The retry number of each try of the deletion, and a hook that runs as a try starts."""

    numbers: list[int] = dataclasses.field(default_factory=list)
    on_start: t.Callable[[int], None] = lambda number: None


@pytest.fixture
def tries() -> t.Iterator[Tries]:
    seen = Tries()
    real = gdpr_tasks._delete_or_erase

    def counted(*args: t.Any) -> None:
        number = gdpr_tasks.delete_user_account.request.retries
        seen.numbers.append(number)
        seen.on_start(number)
        real(*args)

    with patch.object(gdpr_tasks, "_delete_or_erase", counted):
        yield seen


@dataclasses.dataclass
class Account:
    """What the deletion has to take care of."""

    user: RevelUser
    payment_ids: set[t.Any]
    files: list[str]
    paid_payout: ReferralPayout
    calculated_payout: ReferralPayout


def _payout(referral: Referral, status: str, month: int) -> ReferralPayout:
    return ReferralPayout.objects.create(
        referral=referral,
        period_start=date(2026, month, 1),
        period_end=date(2026, month, 28),
        net_platform_fees=Decimal("100.00"),
        payout_amount=Decimal("10.00"),
        currency="EUR",
        status=status,
    )


@pytest.fixture
def account(
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: Factory,
    revel_user_factory: RevelUserFactory,
    png_bytes: bytes,
) -> Account:
    """An account with a live online subscription, fee-bearing payments, referral rows and a picture."""
    site = SiteSettings.get_solo()
    site.platform_business_name = "Revel Platform"
    site.platform_business_address = "Via Roma 1, Roma"
    site.platform_vat_id = "IT12345678901"
    site.platform_vat_country = "IT"
    site.platform_vat_rate = Decimal("22.00")
    site.save()
    holder.profile_picture.save("avatar.png", ContentFile(png_bytes), save=True)
    holder.refresh_from_db()
    files = [file.name for name in account_erasure._PROFILE_FILES if (file := getattr(holder, name))]
    assert files and all(default_storage.exists(name) for name in files)

    tier = MembershipTier.objects.create(organization=organization, name="Retry tier")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
    )
    subscription = MembershipSubscription.objects.create(
        user=holder,
        plan=plan,
        organization=organization,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        stripe_subscription_id="sub_retry",
    )
    payment_ids = {
        MembershipPayment.objects.create(
            subscription=subscription,
            amount=Decimal("10.00"),
            platform_fee=Decimal(fee),
            currency="EUR",
            status=MembershipPayment.PaymentStatus.SUCCEEDED,
            period_start=timezone.now(),
            period_end=timezone.now() + timedelta(days=30),
        ).pk
        for fee in ("0.71", "0.93")
    }
    cancelled = make_ticket(holder, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED)
    payment_ids.add(make_payment(cancelled).pk)

    UserBillingProfile.objects.create(
        user=holder,
        billing_name="Ada Lovelace",
        vat_country_code="AT",
        billing_address="Hauptstr. 1, 1010 Wien",
        self_billing_agreed=True,
    )
    code = ReferralCode.objects.create(user=holder, code="RETRY001")
    referral = Referral.objects.create(
        referral_code=code,
        referred_user=revel_user_factory.create_user(email="referred@example.com"),
        revenue_share_percent=Decimal("15.00"),
    )
    # Staff, so that the forfeit of the unpaid payout mails someone.
    revel_user_factory.create_user(username="staff@example.com", email="staff@example.com", is_staff=True)
    return Account(
        user=holder,
        payment_ids=payment_ids,
        files=files,
        paid_payout=_payout(referral, ReferralPayout.ReferralPayoutStatus.PAID, 1),
        calculated_payout=_payout(referral, ReferralPayout.ReferralPayoutStatus.CALCULATED, 2),
    )


def _confirm_through_api(user: RevelUser) -> None:
    """Confirm the deletion; ``force`` accepts the forfeit of an unpaid referral payout."""
    response = Client().post(
        reverse("api:delete-account-confirm"),
        data={"token": create_deletion_token(user), "force": True},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def _fail_once_late(records_seen: list[int]) -> t.Callable[[t.Any], t.Any]:
    """``purge_user_history`` that the database aborts the first time, after the fee records are written."""
    real = gdpr.purge_user_history

    def purge(pk: t.Any) -> t.Any:
        if not records_seen:
            records_seen.append(PlatformFeeRecord.objects.count())
            raise OperationalError("deadlock detected")
        return real(pk)

    return purge


def test_the_second_try_finishes_the_deletion_and_repeats_nothing(
    account: Account, tries: Tries, stripe_cancel: MagicMock, mailoutbox: list[t.Any]
) -> None:
    records_seen: list[int] = []

    with patch.object(gdpr, "purge_user_history", _fail_once_late(records_seen)):
        _confirm_through_api(account.user)

    assert records_seen == [3]  # the first try failed after it wrote the records
    assert tries.numbers == [0, 1]
    assert not RevelUser.objects.filter(pk=account.user.pk).exists()
    assert set(PlatformFeeRecord.objects.values_list("pk", flat=True)) == account.payment_ids
    assert not Payment.objects.exists()
    assert not MembershipPayment.objects.exists()
    stripe_cancel.assert_called_once()
    assert stripe_cancel.call_args.args[0] == "sub_retry"
    (statement,) = ReferralPayoutStatement.objects.all()
    assert statement.payout_id == account.paid_payout.pk
    paid = ReferralPayout.objects.get()  # the unpaid payout is forfeited
    assert (paid.pk, paid.referral_id) == (account.paid_payout.pk, None)
    assert not Referral.objects.exists()
    assert not ReferralCode.objects.exists()
    assert len([mail for mail in mailoutbox if "forfeited" in mail.subject]) == 1
    assert not [name for name in account.files if default_storage.exists(name)]


def test_between_the_tries_the_account_stays_inactive_and_nothing_is_committed(account: Account, tries: Tries) -> None:
    between: dict[str, t.Any] = {}

    with (
        patch.object(gdpr, "purge_user_history", _fail_once_late([])),
        patch.object(gdpr_tasks, "_after_final_failure", wraps=gdpr_tasks._after_final_failure) as final_failure,
    ):

        def capture(number: int) -> None:
            if number == 1:
                user = RevelUser.objects.get(pk=account.user.pk)
                between.update(
                    is_active=user.is_active,
                    marked=user.deletion_requested_at is not None,
                    final_failures=final_failure.call_count,
                    records=PlatformFeeRecord.objects.count(),
                    payments=Payment.objects.count() + MembershipPayment.objects.count(),
                    files=[default_storage.exists(name) for name in account.files],
                )

        tries.on_start = capture
        _confirm_through_api(account.user)

    assert between == {
        "is_active": False,
        "marked": True,
        "final_failures": 0,
        "records": 0,
        "payments": 3,
        "files": [True] * len(account.files),
    }


def test_when_every_try_fails_the_account_is_active_again(account: Account, tries: Tries) -> None:
    task = gdpr_tasks.delete_user_account

    with (
        patch.object(gdpr, "purge_user_history", side_effect=OperationalError("deadlock detected")),
        patch.object(task, "retry", wraps=task.retry) as retry,
        patch.object(gdpr_tasks, "logger") as log,
    ):
        _confirm_through_api(account.user)

    assert gdpr_tasks.DATABASE_ERROR_RETRIES == 4
    assert tries.numbers == [0, 1, 2, 3, 4]
    assert [c.kwargs["countdown"] for c in retry.call_args_list] == [60, 120, 240, 480]
    assert log.error.call_args_list == [call("account_deletion_failed", user_id=str(account.user.pk))]
    user = RevelUser.objects.get(pk=account.user.pk)
    assert user.is_active
    assert user.deletion_requested_at is None
    assert user.erased_at is None
    assert not PlatformFeeRecord.objects.exists()
    assert all(default_storage.exists(name) for name in account.files)


def test_another_error_is_not_retried(account: Account, tries: Tries) -> None:
    task = gdpr_tasks.delete_user_account

    with (
        patch.object(gdpr, "purge_user_history", side_effect=RuntimeError("x")),
        patch.object(task, "retry", wraps=task.retry) as retry,
        patch.object(gdpr_tasks, "logger") as log,
    ):
        _confirm_through_api(account.user)

    assert tries.numbers == [0]
    retry.assert_not_called()
    assert log.error.call_args_list == [call("account_deletion_failed", user_id=str(account.user.pk))]
    user = RevelUser.objects.get(pk=account.user.pk)
    assert user.is_active
    assert user.deletion_requested_at is None


def test_an_erasure_in_place_finishes_on_the_second_try(
    account: Account, tries: Tries, ended_event_factory: Factory, stripe_cancel: MagicMock
) -> None:
    kept = make_ticket(account.user, ended_event_factory(-timedelta(days=3)))
    kept_payment = make_payment(kept)

    with patch.object(gdpr, "purge_user_history", _fail_once_late([])):
        _confirm_through_api(account.user)

    assert tries.numbers == [0, 1]
    user = RevelUser.objects.get(pk=account.user.pk)
    assert user.erased_at is not None
    assert not user.is_active
    kept.refresh_from_db()
    assert (kept.holder_email, kept.guest_name) == (HOLDER_EMAIL, "Ada L")
    assert list(Payment.objects.values_list("pk", flat=True)) == [kept_payment.pk]
    assert set(PlatformFeeRecord.objects.values_list("pk", flat=True)) == account.payment_ids
    stripe_cancel.assert_called_once()
    assert not [name for name in account.files if default_storage.exists(name)]


def _reactivate(user: RevelUser) -> None:
    RevelUser.objects.filter(pk=user.pk).update(is_active=True)


def _queue_without_mark(user: RevelUser) -> None:
    """Queue the deletion as an admin delete or a ban does: the account is inactive and has no mark."""
    RevelUser.objects.filter(pk=user.pk).update(is_active=False, deletion_requested_at=None)
    gdpr_tasks.delete_user_account.delay(str(user.pk))


@pytest.mark.parametrize("error", [OperationalError("deadlock detected"), ReferralPayoutInFlightError("in flight")])
def test_a_retry_without_a_mark_stops_when_the_account_is_active_again(
    account: Account, tries: Tries, stripe_cancel: MagicMock, error: Exception
) -> None:
    def reactivate_before_the_retry(number: int) -> None:
        if number == 1:
            _reactivate(account.user)

    tries.on_start = reactivate_before_the_retry

    with (
        patch.object(gdpr_tasks, "_cancel_live_subscriptions", side_effect=[error, None]) as cancel,
        patch.object(gdpr_tasks, "logger") as log,
    ):
        _queue_without_mark(account.user)

    assert tries.numbers == [0, 1]
    assert cancel.call_count == 1  # the retry starts no step
    log.info.assert_any_call("account_deletion_skipped_reactivated", user_id=str(account.user.pk))
    log.error.assert_not_called()
    user = RevelUser.objects.get(pk=account.user.pk)
    assert user.is_active
    assert user.erased_at is None
    assert Payment.objects.exists()
    assert not PlatformFeeRecord.objects.exists()


def test_a_retry_without_a_mark_sees_a_reactivation_before_the_locked_check(account: Account, tries: Tries) -> None:
    """The account becomes active during the referral cleanup, after the last check without a lock.

    One thread: the wait for the row lock is not covered.
    """

    def cleanup(user: RevelUser) -> t.Any:
        result = cleanup_referral_data(user)
        if tries.numbers[-1] == 1:
            _reactivate(user)
        return result

    with (
        patch.object(gdpr, "purge_user_history", _fail_once_late([])),
        patch.object(gdpr_tasks, "cleanup_referral_data", cleanup),
    ):
        _queue_without_mark(account.user)

    assert tries.numbers == [0, 1]
    user = RevelUser.objects.get(pk=account.user.pk)
    assert user.is_active
    assert user.erased_at is None
    assert not PlatformFeeRecord.objects.exists()


def test_a_retry_without_a_mark_finishes_when_the_account_stays_inactive(account: Account, tries: Tries) -> None:
    with patch.object(gdpr, "purge_user_history", _fail_once_late([])):
        _queue_without_mark(account.user)

    assert tries.numbers == [0, 1]
    assert not RevelUser.objects.filter(pk=account.user.pk).exists()
    assert set(PlatformFeeRecord.objects.values_list("pk", flat=True)) == account.payment_ids


def test_a_database_error_in_the_sweep_is_final_and_the_next_sweep_deletes_the_account(
    revel_user_factory: RevelUserFactory, organization: Organization, ended_event_factory: Factory
) -> None:
    """The sweep calls the task directly, so it cannot retry."""
    user = revel_user_factory.create_user(email="unverified@example.com", is_active=False, email_verified=False)
    payment = make_payment(make_ticket(user, ended_event_factory(_UPCOMING), status=Ticket.TicketStatus.CANCELLED))
    EmailVerificationReminderTracking.objects.create(
        user=user, deactivation_email_sent_at=timezone.now() - timedelta(days=61)
    )

    with patch.object(gdpr, "purge_user_history", _fail_once_late([])):
        with patch.object(gdpr_tasks, "logger") as log:
            first = delete_old_inactive_accounts()

        assert first["count"] == 0
        assert log.error.call_args_list == [call("account_deletion_failed", user_id=str(user.pk))]
        log.warning.assert_not_called()  # no "account_deletion_retried_after_database_error"
        assert RevelUser.objects.filter(pk=user.pk).exists()
        assert not PlatformFeeRecord.objects.exists()

        assert delete_old_inactive_accounts()["count"] == 1

    assert not RevelUser.objects.filter(pk=user.pk).exists()
    assert list(PlatformFeeRecord.objects.values_list("pk", flat=True)) == [payment.pk]
