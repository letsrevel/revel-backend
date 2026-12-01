"""Tests for the ``pin-organization-referrals-1669`` post-deploy task."""

import typing as t
from decimal import Decimal

import pytest

from accounts.models import Referral, ReferralCode, RevelUser
from common import post_deploy
from events import post_deploy as events_post_deploy
from events.models import Organization

pytestmark = pytest.mark.django_db

TASK_ID = "pin-organization-referrals-1669"


def test_task_is_in_the_real_registry() -> None:
    task = next(task for task in post_deploy.registered() if task.id == TASK_ID)
    assert task.run is events_post_deploy._pin_organization_referrals
    assert task.release == "3.5.0"


def test_task_pins_an_organization_left_unpinned(django_user_model: t.Type[RevelUser]) -> None:
    """An organization that old code created during the rollout gets its owner's referral."""
    owner = django_user_model.objects.create_user(username="o@example.com", email="o@example.com", password="p")
    referrer = django_user_model.objects.create_user(username="r@example.com", email="r@example.com", password="p")
    referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=referrer, code="PD1669"),
        referred_user=owner,
        revenue_share_percent=Decimal("10.00"),
    )
    org = Organization.objects.create(name="Org", owner=owner)
    Organization.objects.filter(pk=org.pk).update(referral=None)

    output = events_post_deploy._pin_organization_referrals()

    org.refresh_from_db()
    assert org.referral_id == referral.pk
    assert output == "Pinned 1 organization(s) to their owner's referral."
