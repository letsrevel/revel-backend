"""Tests for the Stripe-backed membership subscription service (Phase 2)."""

import re
import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
import stripe
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.exceptions import SubscriptionActivationPendingError
from events.models import (
    CustomerProfile,
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationMember,
)
from events.service.subscription import plans as subscription_plans
from events.service.subscription.stripe import checkout as subscription_stripe_checkout

pytestmark = pytest.mark.django_db


# ---- Fixtures ---------------------------------------------------------------


def _make_stripe_connected(org: Organization) -> None:
    """Flip the Stripe Connect flags on an organization."""
    org.stripe_account_id = "acct_test_org"
    org.stripe_charges_enabled = True
    org.stripe_details_submitted = True
    org.save(update_fields=["stripe_account_id", "stripe_charges_enabled", "stripe_details_submitted"])


@pytest.fixture
def stripe_org(organization: Organization) -> Organization:
    """A Stripe-connected organization."""
    _make_stripe_connected(organization)
    return organization


@pytest.fixture
def tier(stripe_org: Organization) -> MembershipTier:
    return MembershipTier.objects.get(organization=stripe_org, name="General membership")


@pytest.fixture
def online_plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    """An ONLINE plan with pre-populated Stripe IDs (skips ensure_stripe_price)."""
    return MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly Online",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit="month",
        period_count=1,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
        stripe_product_id="prod_test",
        stripe_price_id="price_test",
    )


@pytest.fixture
def offline_plan(tier: MembershipTier) -> MembershipSubscriptionPlan:
    """A bare OFFLINE plan."""
    return subscription_plans.create_plan(
        tier,
        name="Monthly Offline",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit="month",
    )


@pytest.fixture
def subscriber(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="online_subscriber", email="online@example.com", password="pass"
    )


# ---- ensure_customer_profile -------------------------------------------------


class TestEnsureCustomerProfile:
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_creates_stripe_customer_and_db_row(
        self,
        mock_create: mock.Mock,
        stripe_org: Organization,
        subscriber: RevelUser,
    ) -> None:
        mock_create.return_value = mock.MagicMock(id="cus_new_123")

        profile = subscription_stripe_checkout.ensure_customer_profile(subscriber, stripe_org)

        assert profile.stripe_customer_id == "cus_new_123"
        assert profile.user == subscriber
        assert profile.organization == stripe_org
        mock_create.assert_called_once()
        # Call goes against the Connect account.
        kwargs = mock_create.call_args.kwargs
        assert kwargs["stripe_account"] == "acct_test_org"
        assert kwargs["email"] == subscriber.email
        # No personal name in the Stripe payload (#848).
        assert "name" not in kwargs

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_reuses_existing_profile(
        self,
        mock_create: mock.Mock,
        stripe_org: Organization,
        subscriber: RevelUser,
    ) -> None:
        existing = CustomerProfile.objects.create(
            user=subscriber, organization=stripe_org, stripe_customer_id="cus_existing"
        )

        profile = subscription_stripe_checkout.ensure_customer_profile(subscriber, stripe_org)

        assert profile.pk == existing.pk
        mock_create.assert_not_called()

    def test_refuses_non_connected_org(
        self,
        organization: Organization,  # not stripe-connected
        subscriber: RevelUser,
    ) -> None:
        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.ensure_customer_profile(subscriber, organization)
        assert exc.value.status_code == 400

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_stripe_failure_raises_502(
        self,
        mock_create: mock.Mock,
        stripe_org: Organization,
        subscriber: RevelUser,
    ) -> None:
        mock_create.side_effect = stripe.error.APIConnectionError("boom")
        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.ensure_customer_profile(subscriber, stripe_org)
        assert exc.value.status_code == 502


# ---- ensure_stripe_price -----------------------------------------------------


class TestEnsureStripePrice:
    def test_offline_plan_is_noop(self, offline_plan: MembershipSubscriptionPlan) -> None:
        with mock.patch("events.service.subscription.stripe.checkout.stripe.Product.create") as p:
            result = subscription_stripe_checkout.ensure_stripe_price(offline_plan)
            p.assert_not_called()
        assert result == offline_plan
        assert offline_plan.stripe_product_id == ""

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Product.create")
    def test_creates_product_and_price_when_missing(
        self,
        mock_product: mock.Mock,
        mock_price: mock.Mock,
        tier: MembershipTier,
    ) -> None:
        plan = MembershipSubscriptionPlan.objects.create(
            tier=tier,
            name="Yearly",
            price=Decimal("100.00"),
            currency="EUR",
            period_unit="year",
            period_count=1,
            payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
        )
        mock_product.return_value = mock.MagicMock(id="prod_new")
        mock_price.return_value = mock.MagicMock(id="price_new")

        result = subscription_stripe_checkout.ensure_stripe_price(plan)

        assert result.stripe_product_id == "prod_new"
        assert result.stripe_price_id == "price_new"
        mock_product.assert_called_once()
        # Generic product name, no tier/plan names or description in the Stripe payload (#848).
        assert mock_product.call_args.kwargs["name"] == "Membership"
        assert "description" not in mock_product.call_args.kwargs
        mock_price.assert_called_once()
        assert mock_price.call_args.kwargs["unit_amount"] == 10000  # 100.00 EUR
        assert mock_price.call_args.kwargs["currency"] == "eur"
        assert mock_price.call_args.kwargs["recurring"] == {"interval": "year", "interval_count": 1}

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.modify")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.retrieve")
    def test_archives_and_recreates_price_when_inputs_change(
        self,
        mock_retrieve: mock.Mock,
        mock_create: mock.Mock,
        mock_modify: mock.Mock,
        online_plan: MembershipSubscriptionPlan,
    ) -> None:
        mock_retrieve.return_value = mock.MagicMock(
            active=True,
            unit_amount=500,  # plan is 10.00 → 1000; mismatch
            currency="eur",
            recurring=mock.MagicMock(interval="month", interval_count=1),
        )
        mock_create.return_value = mock.MagicMock(id="price_v2")

        result = subscription_stripe_checkout.ensure_stripe_price(online_plan)

        mock_modify.assert_called_once_with("price_test", active=False, stripe_account="acct_test_org")
        mock_create.assert_called_once()
        assert result.stripe_price_id == "price_v2"

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.retrieve")
    def test_no_op_when_inputs_unchanged(
        self,
        mock_retrieve: mock.Mock,
        mock_create: mock.Mock,
        online_plan: MembershipSubscriptionPlan,
    ) -> None:
        # A real StripeObject (dict-backed): the cadence check reads the Price via ``.get``.
        mock_retrieve.return_value = stripe.Price.construct_from(
            {
                "active": True,
                "unit_amount": 1000,
                "currency": "eur",
                "recurring": {"interval": "month", "interval_count": 1},
            },
            "price_test",
        )
        result = subscription_stripe_checkout.ensure_stripe_price(online_plan)
        assert result.stripe_price_id == "price_test"
        mock_create.assert_not_called()


# ---- archive_stripe_price ----------------------------------------------------


class TestArchiveStripePrice:
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.modify")
    def test_deactivates_price_for_online(
        self, mock_modify: mock.Mock, online_plan: MembershipSubscriptionPlan
    ) -> None:
        subscription_stripe_checkout.archive_stripe_price(online_plan)
        mock_modify.assert_called_once_with("price_test", active=False, stripe_account="acct_test_org")

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.modify")
    def test_noop_for_offline(self, mock_modify: mock.Mock, offline_plan: MembershipSubscriptionPlan) -> None:
        subscription_stripe_checkout.archive_stripe_price(offline_plan)
        mock_modify.assert_not_called()

    @mock.patch("events.service.subscription.stripe.checkout.stripe.Price.modify")
    def test_swallows_invalid_request(self, mock_modify: mock.Mock, online_plan: MembershipSubscriptionPlan) -> None:
        mock_modify.side_effect = stripe.error.InvalidRequestError("already archived", "id")
        # Must not raise — design intent is record-only cleanup.
        subscription_stripe_checkout.archive_stripe_price(online_plan)


# ---- start_online_subscription ----------------------------------------------


class TestStartOnlineSubscription:
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_return_urls_stay_on_platform_with_active_custom_domain(
        self,
        mock_customer: mock.Mock,
        mock_session: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
        settings: t.Any,
    ) -> None:
        """An org's custom domain never reaches Stripe: return URLs stay on the platform (#1153, #848)."""
        Organization.objects.filter(pk=stripe_org.pk).update(
            custom_domain="events.example.com", custom_domain_enabled=True
        )
        online_plan = MembershipSubscriptionPlan.objects.get(pk=online_plan.pk)
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_session.return_value = mock.MagicMock(id="cs_xyz", url="https://checkout.stripe.com/c/pay/cs_xyz")

        subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        base = settings.FRONTEND_BASE_URL
        kwargs = mock_session.call_args.kwargs
        assert kwargs["success_url"] == f"{base}/org/{stripe_org.id}/membership?membership_success=true"
        assert kwargs["cancel_url"] == f"{base}/org/{stripe_org.id}/membership?membership_cancelled=true"

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_happy_path_returns_checkout_url(
        self,
        mock_customer: mock.Mock,
        mock_session: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_session.return_value = mock.MagicMock(id="cs_xyz", url="https://checkout.stripe.com/c/pay/cs_xyz")

        subscription, checkout_url = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert checkout_url == "https://checkout.stripe.com/c/pay/cs_xyz"
        assert subscription.stripe_checkout_session_id == "cs_xyz"
        # The Stripe Subscription only exists once the session completes.
        assert subscription.stripe_subscription_id is None
        assert subscription.status == MembershipSubscription.SubscriptionStatus.PENDING
        # ONLINE PENDING must not grant member benefits up front.
        assert not OrganizationMember.objects.filter(organization=stripe_org, user=subscriber).exists()

        kwargs = mock_session.call_args.kwargs
        assert kwargs["mode"] == "subscription"
        assert kwargs["customer"] == "cus_abc"
        assert kwargs["line_items"] == [{"price": "price_test", "quantity": 1}]
        assert kwargs["metadata"] == {"membership_subscription_id": str(subscription.pk)}
        assert kwargs["subscription_data"]["metadata"] == {"membership_subscription_id": str(subscription.pk)}
        assert kwargs["stripe_account"] == "acct_test_org"
        # Dedicated membership route (#838), UUID-based so no slug leaks to Stripe (#848).
        assert f"/org/{stripe_org.id}/membership?membership_success=true" in kwargs["success_url"]
        assert f"/org/{stripe_org.id}/membership?membership_cancelled=true" in kwargs["cancel_url"]
        assert isinstance(kwargs["expires_at"], int)

    def test_refuses_offline_plan(
        self,
        offline_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.start_online_subscription(offline_plan, subscriber)
        assert exc.value.status_code == 400

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    def test_abandoned_checkout_resumes_open_session(
        self,
        mock_retrieve: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """Re-subscribing with a PENDING row returns the still-open session's URL.

        Without this, the duplicate-active check would 400 until the Checkout
        Session expires — a member who abandoned the redirect would be locked
        out of subscribing in the meantime.
        """
        pending = MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_pending",
        )
        mock_retrieve.return_value = mock.MagicMock(
            id="cs_pending",
            status="open",
            url="https://checkout.stripe.com/c/pay/cs_pending",
        )

        subscription, checkout_url = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert subscription.pk == pending.pk
        assert checkout_url == "https://checkout.stripe.com/c/pay/cs_pending"
        assert MembershipSubscription.objects.filter(user=subscriber, organization=stripe_org).count() == 1

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    def test_account_row_is_locked_before_the_pending_subscription(
        self,
        mock_retrieve: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        offline_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """Lock order user -> subscription: the resume path must not lock the PENDING row before the account.

        The organization has a live account-less subscription, so the account lock is taken (#1874).
        """
        entry = MembershipRecord.objects.create(
            organization=stripe_org,
            full_name="Pat Register",
            email="pat@example.com",
            tier=offline_plan.tier,
            tier_name=offline_plan.tier.name,
            valid_from=timezone.now(),
            source=MembershipRecord.Source.MANUAL,
        )
        MembershipSubscription.objects.create(
            user=None,
            record=entry,
            plan=offline_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
        )
        MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_pending",
        )
        mock_retrieve.return_value = mock.MagicMock(id="cs_pending", status="open", url="https://x.test/cs_pending")

        with CaptureQueriesContext(connection) as queries:
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        locks = [
            q["sql"]
            for q in queries.captured_queries
            if re.search(r"FOR (NO KEY )?UPDATE", q["sql"]) and q["sql"].startswith("SELECT")
        ]
        assert re.search(r'FROM "accounts_reveluser".* FOR NO KEY UPDATE', locks[0]), locks[0]
        first_sub = next(i for i, sql in enumerate(locks) if re.search(r'FROM "events_membershipsubscription"', sql))
        assert first_sub > 0

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    def test_no_account_lock_without_a_live_accountless_subscription(
        self,
        mock_retrieve: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """No account-less row to move: no account lock, so none is held across the Stripe calls (#1874)."""
        MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_pending",
        )
        mock_retrieve.return_value = mock.MagicMock(id="cs_pending", status="open", url="https://x.test/cs_pending")

        with CaptureQueriesContext(connection) as queries:
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert not [
            q["sql"]
            for q in queries.captured_queries
            if re.search(r'FROM "accounts_reveluser".* FOR (NO KEY )?UPDATE', q["sql"])
        ]

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_expired_pending_checkout_is_cleared_and_recreated(
        self,
        mock_customer: mock.Mock,
        mock_retrieve: mock.Mock,
        mock_create: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """A Stripe-side expired pending session is cleared and a fresh one minted."""
        stale = MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_stale",
        )
        mock_retrieve.return_value = mock.MagicMock(id="cs_stale", status="expired")
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_create.return_value = mock.MagicMock(id="cs_fresh", url="https://checkout.stripe.com/c/pay/cs_fresh")

        subscription, checkout_url = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert subscription.pk != stale.pk
        assert subscription.stripe_checkout_session_id == "cs_fresh"
        assert checkout_url == "https://checkout.stripe.com/c/pay/cs_fresh"
        assert not MembershipSubscription.objects.filter(pk=stale.pk).exists()

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_stale_revival_row_reverts_to_expired_instead_of_deleting(
        self,
        mock_customer: mock.Mock,
        mock_retrieve: mock.Mock,
        mock_create: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """A superseded PENDING row with payment history keeps its ledger.

        Deleting it would cascade-delete the MembershipPayment rows a revival
        row carries; it is reverted to EXPIRED instead (its expired_at is
        still set from the original expiry).
        """
        expired_at = timezone.now() - timedelta(days=2)
        stale = MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_revival_stale",
            expired_at=expired_at,
        )
        MembershipPayment.objects.create(
            subscription=stale,
            amount=Decimal("10.00"),
            currency="EUR",
            period_start=timezone.now() - timedelta(days=40),
            period_end=timezone.now() - timedelta(days=10),
        )
        mock_retrieve.return_value = mock.MagicMock(id="cs_revival_stale", status="expired")
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_create.return_value = mock.MagicMock(id="cs_fresh2", url="https://checkout.stripe.com/c/pay/cs_fresh2")

        subscription, _ = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert subscription.pk != stale.pk
        stale.refresh_from_db()
        assert stale.status == MembershipSubscription.SubscriptionStatus.EXPIRED
        assert stale.stripe_checkout_session_id == ""
        assert stale.expired_at == expired_at
        assert stale.payments.count() == 1

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.expire")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_open_session_for_different_plan_is_expired_and_replaced(
        self,
        mock_customer: mock.Mock,
        mock_retrieve: mock.Mock,
        mock_create: mock.Mock,
        mock_expire: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        tier: MembershipTier,
        subscriber: RevelUser,
    ) -> None:
        """Choosing a different plan expires the old open session best-effort."""
        other_plan = MembershipSubscriptionPlan.objects.create(
            tier=tier,
            name="Yearly Online",
            price=Decimal("100.00"),
            currency="EUR",
            period_unit="year",
            period_count=1,
            payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
            stripe_product_id="prod_other",
            stripe_price_id="price_other",
        )
        stale = MembershipSubscription.objects.create(
            user=subscriber,
            plan=other_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_other_plan",
        )
        mock_retrieve.return_value = mock.MagicMock(
            id="cs_other_plan", status="open", url="https://checkout.stripe.com/c/pay/cs_other_plan"
        )
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_create.return_value = mock.MagicMock(id="cs_new_plan", url="https://checkout.stripe.com/c/pay/cs_new")

        subscription, _ = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        mock_expire.assert_called_once_with("cs_other_plan", stripe_account="acct_test_org")
        assert subscription.pk != stale.pk
        assert subscription.plan_id == online_plan.pk

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    def test_completed_session_raises_activation_pending(
        self,
        mock_retrieve: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """Session completed elsewhere with webhooks still in flight — never mint a second sub."""
        MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_paid_lagging",
        )
        mock_retrieve.return_value = mock.MagicMock(id="cs_paid_lagging", status="complete")

        with pytest.raises(SubscriptionActivationPendingError):
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.expire")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.retrieve")
    def test_expire_rejected_raises_activation_pending(
        self,
        mock_retrieve: mock.Mock,
        mock_expire: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        tier: MembershipTier,
        subscriber: RevelUser,
    ) -> None:
        """The member completed the old session mid-round-trip: expire is rejected → activation pending."""
        other_plan = MembershipSubscriptionPlan.objects.create(
            tier=tier,
            name="Yearly Online",
            price=Decimal("100.00"),
            currency="EUR",
            period_unit="year",
            period_count=1,
            payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
            stripe_product_id="prod_other",
            stripe_price_id="price_other",
        )
        MembershipSubscription.objects.create(
            user=subscriber,
            plan=other_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_other_plan",
        )
        mock_retrieve.return_value = mock.MagicMock(
            id="cs_other_plan", status="open", url="https://checkout.stripe.com/c/pay/cs_other_plan"
        )
        mock_expire.side_effect = stripe.error.InvalidRequestError("not in status open", param=None)

        with pytest.raises(SubscriptionActivationPendingError):
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

    def test_pending_with_linked_subscription_raises_activation_pending(
        self,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """A PENDING row that already has its Stripe Subscription linked is paid — activation pending."""
        MembershipSubscription.objects.create(
            user=subscriber,
            plan=online_plan,
            organization=stripe_org,
            status=MembershipSubscription.SubscriptionStatus.PENDING,
            stripe_checkout_session_id="cs_done",
            stripe_subscription_id="sub_linked",
        )
        with pytest.raises(SubscriptionActivationPendingError):
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

    def test_refuses_archived_plan(
        self,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        online_plan.is_active = False
        online_plan.save(update_fields=["is_active"])
        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)
        assert exc.value.status_code == 400

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_stripe_failure_rolls_back_local_row(
        self,
        mock_customer: mock.Mock,
        mock_session: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_session.side_effect = stripe.error.CardError("declined", "card", "card_declined")

        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert exc.value.status_code == 502
        assert not MembershipSubscription.objects.filter(user=subscriber, organization=stripe_org).exists()

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_missing_session_url_deletes_local_row(
        self,
        mock_customer: mock.Mock,
        mock_session: mock.Mock,
        stripe_org: Organization,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """No session URL means the member can't pay — drop the local row so they can retry."""
        mock_customer.return_value = mock.MagicMock(id="cus_abc")
        mock_session.return_value = mock.MagicMock(id="cs_orphan", url=None)

        with pytest.raises(HttpError) as exc:
            subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        assert exc.value.status_code == 502
        # Local row must not survive — otherwise the partial-unique index
        # blocks the user from retrying.
        assert not MembershipSubscription.objects.filter(user=subscriber, organization=stripe_org).exists()

    @mock.patch("events.service.subscription.stripe.checkout.stripe.checkout.Session.create")
    @mock.patch("events.service.subscription.stripe.checkout.stripe.Customer.create")
    def test_idempotency_keys_are_set(
        self,
        mock_customer: mock.Mock,
        mock_session: mock.Mock,
        online_plan: MembershipSubscriptionPlan,
        subscriber: RevelUser,
    ) -> None:
        """Customer + Checkout Session Stripe calls carry deterministic idempotency keys."""
        mock_customer.return_value = mock.MagicMock(id="cus_idem")
        mock_session.return_value = mock.MagicMock(id="cs_idem", url="https://checkout.stripe.com/c/pay/cs_idem")

        subscription, _ = subscription_stripe_checkout.start_online_subscription(online_plan, subscriber)

        customer_key = mock_customer.call_args.kwargs["idempotency_key"]
        assert customer_key == f"cust:{subscriber.pk}:{online_plan.tier.organization_id}"
        session_key = mock_session.call_args.kwargs["idempotency_key"]
        assert session_key == f"sub-checkout:{subscription.pk}"
