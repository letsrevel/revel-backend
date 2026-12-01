"""Tests for the post-rollout ``pin_organization_referrals`` command (#1669)."""

import typing as t
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models import Referral, ReferralCode, RevelUser
from events.models import Organization

pytestmark = pytest.mark.django_db


def _user(model: t.Type[RevelUser], name: str) -> RevelUser:
    return model.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com", password="pass")


def _org_created_by_old_code(django_user_model: t.Type[RevelUser]) -> tuple[Organization, Referral]:
    """An organization whose owner has a referral but no pin, as old code creates it during a rollout."""
    owner = _user(django_user_model, "owner")
    referral = Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=_user(django_user_model, "referrer"), code="PIN1"),
        referred_user=owner,
        revenue_share_percent=Decimal("10.00"),
    )
    org = Organization.objects.create(name="Org", owner=owner)
    Organization.objects.filter(pk=org.pk).update(referral=None)
    return org, referral


def test_command_pins_organization_left_unpinned(django_user_model: t.Type[RevelUser]) -> None:
    """The command pins the owner's referral on an organization the backfill missed and reports the count."""
    org, referral = _org_created_by_old_code(django_user_model)
    _user(django_user_model, "plain")  # an owner without a referral is not counted
    Organization.objects.create(name="Plain", owner=RevelUser.objects.get(username="plain@example.com"))
    out = StringIO()

    call_command("pin_organization_referrals", stdout=out)

    org.refresh_from_db()
    assert org.referral_id == referral.pk
    assert "Pinned 1 organization(s)" in out.getvalue()


def test_command_dry_run_writes_nothing(django_user_model: t.Type[RevelUser]) -> None:
    """``--dry-run`` reports the count and leaves the pin null."""
    org, _ = _org_created_by_old_code(django_user_model)
    out = StringIO()

    call_command("pin_organization_referrals", "--dry-run", stdout=out)

    org.refresh_from_db()
    assert org.referral_id is None
    assert "Would pin 1 organization(s)" in out.getvalue()
