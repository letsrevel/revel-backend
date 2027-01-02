"""Tests for the nightly cancel of a Stripe subscription that was paid after its row ended (#2169).

The ended row gets no link to that subscription. ``events.reconcile_stripe_subscriptions``
starts ``events.cancel_unlinked_stripe_subscriptions``, which finds it through the Checkout
Session id of the row, and cancels it until Stripe confirms.
"""

import datetime
import typing as t
from decimal import Decimal
from unittest import mock

import pytest
import stripe
from celery.exceptions import SoftTimeLimitExceeded
from django.utils import timezone
from kombu.exceptions import OperationalError

from accounts.models import RevelUser
from events.models import MembershipSubscription, MembershipSubscriptionPlan, MembershipTier, Organization
from events.service.stripe_webhooks import StripeEventHandler
from events.service.subscription import cancel_subscriptions_for_membership_loss
from events.tasks.subscriptions import cancel_unlinked_stripe_subscriptions, reconcile_stripe_subscriptions

pytestmark = pytest.mark.django_db

Status = MembershipSubscription.SubscriptionStatus
SESSION_ID = "cs_late"
STRIPE_SUB_ID = "sub_late"
NETWORK_ERROR = stripe.error.APIConnectionError("network down")


@pytest.fixture
def online_plan(organization: Organization) -> MembershipSubscriptionPlan:
    return MembershipSubscriptionPlan.objects.create(
        tier=MembershipTier.objects.get(organization=organization, name="General membership"),
        name="Online late",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE,
        stripe_price_id="price_late",
        stripe_product_id="prod_late",
    )


@pytest.fixture
def make_row(
    online_plan: MembershipSubscriptionPlan, django_user_model: type[RevelUser]
) -> t.Callable[..., MembershipSubscription]:
    """Build an ONLINE row, by default ended and with only a Checkout Session id."""

    def _make(name: str = "late", **overrides: t.Any) -> MembershipSubscription:
        fields: dict[str, t.Any] = {
            "status": Status.CANCELLED,
            "stripe_checkout_session_id": SESSION_ID,
            **overrides,
        }
        return MembershipSubscription.objects.create(
            user=django_user_model.objects.create_user(username=name, email=f"{name}@example.com", password="pass"),
            plan=online_plan,
            organization=online_plan.tier.organization,
            **fields,
        )

    return _make


@pytest.fixture
def stripe_api() -> t.Iterator[mock.MagicMock]:
    """The Stripe calls of the nightly task. Each one is a child of the returned mock."""
    api = mock.MagicMock()
    with (
        mock.patch("stripe.checkout.Session.retrieve", api.session_retrieve),
        mock.patch("stripe.Subscription.cancel", api.cancel),
    ):
        yield api


def _session(
    row: MembershipSubscription,
    *,
    sub_status: str = "active",
    session_owner: str | None = None,
    sub_owner: str | None = None,
) -> dict[str, t.Any]:
    """A completed session with its subscription expanded, as the task asks for it."""
    return {
        "id": row.stripe_checkout_session_id,
        "status": "complete",
        "metadata": {"membership_subscription_id": session_owner or str(row.pk)},
        "subscription": {
            "id": STRIPE_SUB_ID,
            "status": sub_status,
            "metadata": {"membership_subscription_id": sub_owner or str(row.pk)},
        },
    }


def _completed_event(row: MembershipSubscription) -> mock.MagicMock:
    session = {**_session(row), "mode": "subscription", "payment_status": "paid", "subscription": STRIPE_SUB_ID}
    event = mock.MagicMock(spec=stripe.Event)
    event.__iter__.return_value = iter({"id": "evt_late", "type": "checkout.session.completed"}.items())
    event.type = "checkout.session.completed"
    event.account = row.organization.stripe_account_id
    event.data = mock.MagicMock()
    event.data.object = session
    return event


def test_failed_cancel_after_a_removal_is_sent_again_by_the_nightly_task(
    make_row: t.Callable[..., MembershipSubscription],
    stripe_api: mock.MagicMock,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The full path of the issue: removal, failed expire, payment, failed cancel, nightly retry."""
    row = make_row(status=Status.PENDING)
    Organization.objects.filter(pk=row.organization_id).update(stripe_account_id="acct_late")
    row.refresh_from_db()
    assert row.user is not None
    with (
        mock.patch("stripe.checkout.Session.expire", side_effect=NETWORK_ERROR),
        django_capture_on_commit_callbacks(execute=True),
    ):
        cancel_subscriptions_for_membership_loss(row.user, row.organization)
    stripe_api.cancel.side_effect = NETWORK_ERROR
    with django_capture_on_commit_callbacks(execute=True):
        StripeEventHandler(_completed_event(row)).handle()
    assert stripe_api.cancel.call_count == 1

    # The outage lasts one more night, then Stripe answers.
    stripe_api.session_retrieve.return_value = _session(row)
    failed = cancel_unlinked_stripe_subscriptions()
    stripe_api.cancel.side_effect = None
    done = cancel_unlinked_stripe_subscriptions()

    assert (failed["errors"], failed["cancelled"]) == (1, 0)
    assert (done["errors"], done["cancelled"]) == (0, 1)
    assert stripe_api.cancel.call_args_list == [mock.call(STRIPE_SUB_ID, stripe_account="acct_late")] * 3
    stripe_api.session_retrieve.assert_called_with(SESSION_ID, expand=["subscription"], stripe_account="acct_late")
    row.refresh_from_db()
    assert (row.status, row.stripe_subscription_id) == (Status.CANCELLED, None)


@pytest.mark.parametrize("sub_status", ["canceled", "incomplete_expired"])
def test_subscription_already_closed_at_stripe_gets_no_cancel(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock, sub_status: str
) -> None:
    stripe_api.session_retrieve.return_value = _session(make_row(), sub_status=sub_status)

    counters = cancel_unlinked_stripe_subscriptions()

    stripe_api.session_retrieve.assert_called_once()
    stripe_api.cancel.assert_not_called()
    assert (counters["errors"], counters["cancelled"]) == (0, 0)


def test_cancel_of_a_subscription_that_is_gone_counts_as_done(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    stripe_api.session_retrieve.return_value = _session(make_row())
    stripe_api.cancel.side_effect = stripe.error.InvalidRequestError(
        "No such subscription", param="id", code="resource_missing"
    )

    counters = cancel_unlinked_stripe_subscriptions()

    stripe_api.cancel.assert_called_once()
    assert (counters["errors"], counters["cancelled"]) == (0, 1)


def test_session_without_a_subscription_gets_no_cancel(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    """The person never paid: the session is open or expired."""
    stripe_api.session_retrieve.return_value = {**_session(make_row()), "status": "expired", "subscription": None}

    counters = cancel_unlinked_stripe_subscriptions()

    stripe_api.session_retrieve.assert_called_once()
    stripe_api.cancel.assert_not_called()
    assert counters["errors"] == 0


@pytest.mark.parametrize("other", ["session_owner", "sub_owner"])
def test_subscription_of_another_row_is_never_cancelled(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock, other: str
) -> None:
    other_row = make_row("other", status=Status.ACTIVE, stripe_checkout_session_id="")
    owner = {other: str(other_row.pk)}
    stripe_api.session_retrieve.return_value = _session(make_row(), **t.cast(t.Any, owner))

    counters = cancel_unlinked_stripe_subscriptions()

    stripe_api.session_retrieve.assert_called_once()
    stripe_api.cancel.assert_not_called()
    assert counters["cancelled"] == 0


def test_subscription_linked_to_a_live_row_is_never_cancelled(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    """The metadata names the ended row, but a live membership carries the link."""
    make_row("linked", status=Status.ACTIVE, stripe_checkout_session_id="", stripe_subscription_id=STRIPE_SUB_ID)
    stripe_api.session_retrieve.return_value = _session(make_row())

    counters = cancel_unlinked_stripe_subscriptions()

    stripe_api.session_retrieve.assert_called_once()
    stripe_api.cancel.assert_not_called()
    assert counters["cancelled"] == 0


def test_rows_outside_the_scope_make_no_session_read(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    """A live row, a row that ended over 30 days ago, and a row without a session id."""
    make_row("live", status=Status.ACTIVE)
    make_row("no_session", stripe_checkout_session_id="")
    old = make_row("old")
    MembershipSubscription.objects.filter(pk=old.pk).update(updated_at=timezone.now() - datetime.timedelta(days=31))

    cancel_unlinked_stripe_subscriptions()

    stripe_api.session_retrieve.assert_not_called()
    stripe_api.cancel.assert_not_called()


def test_row_that_ended_29_days_ago_is_still_retried(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    row = make_row()
    MembershipSubscription.objects.filter(pk=row.pk).update(updated_at=timezone.now() - datetime.timedelta(days=29))
    stripe_api.session_retrieve.return_value = _session(row)

    assert cancel_unlinked_stripe_subscriptions()["cancelled"] == 1


def test_nightly_reconcile_starts_the_task_before_its_own_work(
    make_row: t.Callable[..., MembershipSubscription],
) -> None:
    """A reconcile run that fails or uses up its time limit must not stop the cancel."""
    make_row(status=Status.ACTIVE, stripe_subscription_id="sub_linked")
    with (
        mock.patch("events.tasks.subscriptions.cancel_unlinked_stripe_subscriptions.delay") as delay,
        mock.patch("stripe.Subscription.retrieve", side_effect=SoftTimeLimitExceeded),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        reconcile_stripe_subscriptions()

    delay.assert_called_once_with()


def test_broker_failure_does_not_stop_the_nightly_reconcile(make_row: t.Callable[..., MembershipSubscription]) -> None:
    make_row(stripe_subscription_id="sub_linked")
    with (
        mock.patch(
            "events.tasks.subscriptions.cancel_unlinked_stripe_subscriptions.delay", side_effect=OperationalError
        ),
        mock.patch("stripe.Subscription.retrieve", return_value={"id": "sub_linked", "status": "canceled"}),
    ):
        assert reconcile_stripe_subscriptions()["checked"] == 1


def test_one_failed_session_read_does_not_stop_the_next_rows(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    # The task reads the newest row first, so the good row comes after both failures.
    rows = {
        "cs_good": make_row("good", stripe_checkout_session_id="cs_good"),
        "cs_down": make_row("down", stripe_checkout_session_id="cs_down"),
        "cs_gone": make_row("gone", stripe_checkout_session_id="cs_gone"),
    }

    def retrieve(session_id: str, **kwargs: t.Any) -> dict[str, t.Any]:
        if session_id == "cs_gone":
            raise stripe.error.InvalidRequestError("No such session", param="id", code="resource_missing")
        if session_id == "cs_down":
            raise NETWORK_ERROR
        return _session(rows[session_id])

    stripe_api.session_retrieve.side_effect = retrieve

    counters = cancel_unlinked_stripe_subscriptions()

    assert [call.args[0] for call in stripe_api.session_retrieve.call_args_list] == ["cs_gone", "cs_down", "cs_good"]
    assert (counters["missing"], counters["errors"], counters["cancelled"]) == (1, 1, 1)
    stripe_api.cancel.assert_called_once_with(STRIPE_SUB_ID)


def test_removal_moves_the_30_day_window(
    make_row: t.Callable[..., MembershipSubscription], stripe_api: mock.MagicMock
) -> None:
    """The window starts when the row ends, not when the person opened the checkout."""
    row = make_row(status=Status.PENDING)
    MembershipSubscription.objects.filter(pk=row.pk).update(updated_at=timezone.now() - datetime.timedelta(days=40))
    assert row.user is not None
    cancel_subscriptions_for_membership_loss(row.user, row.organization)
    stripe_api.session_retrieve.return_value = _session(row)

    assert cancel_unlinked_stripe_subscriptions()["cancelled"] == 1
