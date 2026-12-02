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


def test_task_never_overwrites_an_existing_pin(django_user_model: t.Type[RevelUser]) -> None:
    """A pinned organization keeps its pin even when its current owner has another referral (#1669, #1668).

    This is the state after an ownership transfer: the task must only fill null pins.
    """
    creator_referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(
            user=django_user_model.objects.create_user(username="r1@example.com", email="r1@example.com", password="p"),
            code="PD1",
        ),
        referred_user=None,
        revenue_share_percent=Decimal("10.00"),
    )
    new_owner = django_user_model.objects.create_user(username="n@example.com", email="n@example.com", password="p")
    Referral.objects.create(
        referral_code=ReferralCode.objects.create(
            user=django_user_model.objects.create_user(username="r2@example.com", email="r2@example.com", password="p"),
            code="PD2",
        ),
        referred_user=new_owner,
        revenue_share_percent=Decimal("20.00"),
    )
    org = Organization.objects.create(name="Org", owner=new_owner)
    Organization.objects.filter(pk=org.pk).update(referral=creator_referral)  # the creator's pin, kept on transfer

    output = events_post_deploy._pin_organization_referrals()

    org.refresh_from_db()
    assert org.referral_id == creator_referral.pk
    assert output == "Pinned 0 organization(s) to their owner's referral."


def test_milestone_backfill_task_is_in_the_real_registry() -> None:
    task = next(task for task in post_deploy.registered() if task.id == "backfill-organization-milestones-1681")
    assert task.run is events_post_deploy._backfill_organization_milestones
    assert task.release == "3.5.0"
