"""Locked re-reads of rows deleted after the caller loaded them answer 4xx, not 500 (#1701).

Each test deletes the row, then calls the service with the stale instance. This is what a concurrent delete that
commits before the lock does. A deleted row answers 404; the caller's own deleted account answers 403.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.http import Http404
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import (
    MembershipPayment,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    MembershipTier,
    Organization,
    OrganizationDomain,
)
from events.service import custom_domain_service
from events.service.organization_service import lifecycle
from events.service.subscription import refunds as subscription_refunds

pytestmark = pytest.mark.django_db


@pytest.fixture
def payment(organization: Organization, nonmember_user: RevelUser) -> MembershipPayment:
    """A succeeded membership payment."""
    tier = MembershipTier.objects.create(organization=organization, name="Pro")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly",
        price=Decimal("10"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
    )
    start = timezone.now() - timedelta(days=10)
    end = timezone.now() + timedelta(days=20)
    subscription = MembershipSubscription.objects.create(
        user=nonmember_user,
        plan=plan,
        organization=organization,
        status=MembershipSubscription.SubscriptionStatus.ACTIVE,
        current_period_start=start,
        current_period_end=end,
    )
    return MembershipPayment.objects.create(
        subscription=subscription,
        amount=plan.price,
        currency=plan.currency,
        status=MembershipPayment.PaymentStatus.SUCCEEDED,
        period_start=start,
        period_end=end,
    )


def test_refund_of_a_deleted_payment_answers_404(payment: MembershipPayment) -> None:
    """The stale payment is gone before the lock: 404, and no other payment changes."""
    MembershipPayment.objects.filter(pk=payment.pk).delete()

    with pytest.raises(Http404):
        subscription_refunds.refund_payment(payment, recorded_by=None)

    assert MembershipPayment.objects.count() == 0
    assert MembershipSubscription.objects.get(pk=payment.subscription_id).status == (
        MembershipSubscription.SubscriptionStatus.ACTIVE
    )


def test_locked_owner_id_of_a_deleted_organization_answers_404() -> None:
    """An organization id that no longer exists: 404."""
    with pytest.raises(Http404):
        lifecycle.locked_owner_id(uuid.uuid4())


def test_locked_owner_id_of_a_live_organization_returns_the_owner(organization: Organization) -> None:
    """Control: the owner id comes back."""
    assert lifecycle.locked_owner_id(organization.pk) == organization.owner_id


def test_lock_user_and_check_can_own_for_a_deleted_user_answers_403(nonmember_user: RevelUser) -> None:
    """The caller's account was deleted: 403 with the account message."""
    RevelUser.objects.filter(pk=nonmember_user.pk).delete()

    with pytest.raises(HttpError) as exc:
        lifecycle.lock_user_and_check_can_own(nonmember_user)

    assert exc.value.status_code == 403
    assert "This account is being deleted." in str(exc.value.message)


def test_activate_domain_of_a_deleted_organization_answers_404(organization: Organization) -> None:
    """The domain row is stale: the organization lock finds the row gone, and the stale domain is not saved."""
    organization.custom_domain_enabled = True
    organization.save(update_fields=["custom_domain_enabled"])
    domain = OrganizationDomain.objects.create(organization=organization, hostname="events.example.com")
    Organization.objects.filter(pk=organization.pk).delete()

    with pytest.raises(Http404):
        custom_domain_service.activate_domain(domain)

    assert OrganizationDomain.objects.count() == 0
    assert domain.status == OrganizationDomain.Status.PENDING
