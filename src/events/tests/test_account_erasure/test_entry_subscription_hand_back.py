"""Account erasure hands entry-origin subscriptions back to the register entry on both paths (#1874)."""

import typing as t
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from events.models import (
    Event,
    MembershipPayment,
    MembershipRecord,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    Ticket,
)
from events.service.member_register_linking import link_record
from events.tests.test_account_erasure.conftest import make_ticket

pytestmark = pytest.mark.django_db


def test_erase_in_place_keeps_the_entry_subscription_and_its_payment(
    holder: RevelUser,
    organization: Organization,
    ended_event_factory: t.Callable[[timedelta], Event],
) -> None:
    """An account that keeps a ticket is erased in place; the cascade must not take the subscription with it."""
    tier = MembershipTier.objects.create(organization=organization, name="Hand Back Gold")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Yearly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.OFFLINE,
    )
    record = MembershipRecord.objects.create(
        organization=organization,
        user=None,
        full_name="Pat Register",
        email="pat@example.com",
        tier=tier,
        tier_name=tier.name,
        valid_from=timezone.now(),
        source=MembershipRecord.Source.MANUAL,
        invite_token="tok",
    )
    sub = MembershipSubscription.objects.create(
        plan=plan, organization=organization, record=record, status=MembershipSubscription.SubscriptionStatus.ACTIVE
    )
    now = timezone.now()
    payment = MembershipPayment.objects.create(
        subscription=sub,
        amount=Decimal("10"),
        currency="EUR",
        status=MembershipPayment.PaymentStatus.SUCCEEDED,
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=30),
        occurred_at=now - timedelta(days=1),
    )
    link_record(record, holder, token="tok")
    ticket = make_ticket(holder, ended_event_factory(-timedelta(days=2)))

    delete_user_account(str(holder.pk))

    holder.refresh_from_db()
    assert holder.erased_at is not None  # the erase-in-place path ran
    assert Ticket.objects.filter(pk=ticket.pk).exists()
    sub.refresh_from_db()
    assert sub.user_id is None and sub.record_id == record.pk
    assert MembershipPayment.objects.get(pk=payment.pk).subscription_id == sub.pk
