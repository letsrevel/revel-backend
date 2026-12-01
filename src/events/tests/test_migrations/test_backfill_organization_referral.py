"""Tests for the 0161 backfill that pins each organization to its owner's referral (#1669).

The migration function runs against Django's live app registry (same pattern as the other backfill tests).
"""

import importlib
import typing as t
from decimal import Decimal

import pytest
from django.apps import apps as django_apps

from accounts.models import Referral, ReferralCode, RevelUser
from events.models import Organization

pytestmark = pytest.mark.django_db

# The migration module name starts with a digit, so it can't be a normal import.
_migration = importlib.import_module("events.migrations.0161_backfill_organization_referral")
pin_owner_referral = _migration.pin_owner_referral
_reverse = _migration.Migration.operations[0].reverse_code


def _user(model: t.Type[RevelUser], name: str) -> RevelUser:
    return model.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com", password="pass")


def _referral(model: t.Type[RevelUser], referred: RevelUser | None, code: str) -> Referral:
    return Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=_user(model, f"referrer-{code}"), code=code),
        referred_user=referred,
        revenue_share_percent=Decimal("10.00"),
    )


def test_backfill_pins_owner_referral_and_leaves_others(django_user_model: t.Type[RevelUser]) -> None:
    """Pins the current owner's referral, leaves unreferred owners null and never moves an existing pin."""
    referred_owner = _user(django_user_model, "referred")
    plain_owner = _user(django_user_model, "plain")
    pinned_owner = _user(django_user_model, "pinned")
    owner_referral = _referral(django_user_model, referred_owner, "BF1")
    other_referral = _referral(django_user_model, None, "BF2")
    _referral(django_user_model, pinned_owner, "BF3")

    referred_org = Organization.objects.create(name="Referred", owner=referred_owner)
    plain_org = Organization.objects.create(name="Plain", owner=plain_owner)
    pinned_org = Organization.objects.create(name="Pinned", owner=pinned_owner)
    # The state before the deploy: no pins at all, except one set by hand to a different referral.
    Organization.objects.update(referral=None)
    Organization.objects.filter(pk=pinned_org.pk).update(referral=other_referral)

    pin_owner_referral(django_apps, None)

    referred_org.refresh_from_db()
    plain_org.refresh_from_db()
    pinned_org.refresh_from_db()
    assert referred_org.referral_id == owner_referral.pk
    assert plain_org.referral_id is None
    assert pinned_org.referral_id == other_referral.pk


def test_backfill_is_idempotent_and_reverse_keeps_pins(django_user_model: t.Type[RevelUser]) -> None:
    """Running the backfill twice changes nothing; the reverse keeps every pin.

    A pin is fixed once set. A reverse that cleared the pins would let a re-apply pin the current owner's referral
    instead (the reverse of 0160 drops the column, so a full rollback removes the pins anyway).
    """
    owner = _user(django_user_model, "owner")
    referral = _referral(django_user_model, owner, "BF4")
    org = Organization.objects.create(name="Org", owner=owner)
    Organization.objects.update(referral=None)

    pin_owner_referral(django_apps, None)
    pin_owner_referral(django_apps, None)
    org.refresh_from_db()
    assert org.referral_id == referral.pk

    _reverse(django_apps, None)
    org.refresh_from_db()
    assert org.referral_id == referral.pk
