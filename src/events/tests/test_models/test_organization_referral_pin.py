"""Tests for the referral pin on Organization (#1669)."""

import typing as t
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Referral, ReferralCode, RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

pytestmark = pytest.mark.django_db


def _user(model: t.Type[RevelUser], name: str) -> RevelUser:
    return model.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com", password="pass")


def _referral(model: t.Type[RevelUser], referred: RevelUser, code: str, percent: str = "10.00") -> Referral:
    return Referral.objects.create(
        referral_code=ReferralCode.objects.create(user=_user(model, f"referrer-{code}"), code=code),
        referred_user=referred,
        revenue_share_percent=Decimal(percent),
    )


def test_organization_created_by_referred_user_is_pinned(django_user_model: t.Type[RevelUser]) -> None:
    """An organization created by a referred user is pinned to that user's referral."""
    owner = _user(django_user_model, "owner")
    referral = _referral(django_user_model, owner, "PIN1")

    org = Organization.objects.create(name="Pinned Org", owner=owner)

    assert org.referral_id == referral.pk
    assert list(referral.pinned_organizations.all()) == [org]


def test_organization_created_by_plain_user_has_no_referral(django_user_model: t.Type[RevelUser]) -> None:
    """An organization created by a user without a referral stays unpinned."""
    org = Organization.objects.create(name="Plain Org", owner=_user(django_user_model, "plain"))

    assert org.referral_id is None


def test_referral_created_after_organization_pins_it(django_user_model: t.Type[RevelUser]) -> None:
    """A referral recorded after the organization exists pins it through the post_save signal."""
    owner = _user(django_user_model, "late")
    org = Organization.objects.create(name="Late Org", owner=owner)
    assert org.referral_id is None

    referral = _referral(django_user_model, owner, "PIN2")

    org.refresh_from_db()
    assert org.referral_id == referral.pk


def test_referral_pin_locks_the_referred_user_before_the_update(django_user_model: t.Type[RevelUser]) -> None:
    """The receiver locks the referred user's row, then pins (#1669).

    Organization creation holds the same lock, so a referral recorded while the user creates an organization either
    sees the new organization or makes the create wait. Lock order: the user row, then the organization.
    """
    owner = _user(django_user_model, "locked")
    Organization.objects.create(name="Locked Org", owner=owner)

    with CaptureQueriesContext(connection) as ctx:
        _referral(django_user_model, owner, "PIN9")

    sqls = [q["sql"] for q in ctx.captured_queries]
    lock = next(i for i, q in enumerate(sqls) if "accounts_reveluser" in q and "FOR NO KEY UPDATE" in q)
    update = next(i for i, q in enumerate(sqls) if q.startswith("UPDATE") and "events_organization" in q)
    assert lock < update


def test_later_referral_save_does_not_move_existing_pin(django_user_model: t.Type[RevelUser]) -> None:
    """Saving another referral of the owner never moves an existing pin."""
    owner = _user(django_user_model, "owner")
    first = _referral(django_user_model, owner, "PIN3")
    org = Organization.objects.create(name="Org", owner=owner)
    assert org.referral_id == first.pk

    Referral.objects.filter(pk=first.pk).update(referred_user=None)
    second = _referral(django_user_model, owner, "PIN4", percent="20.00")
    second.save()

    org.refresh_from_db()
    assert org.referral_id == first.pk


def test_existing_referral_save_does_not_pin_organization_after_owner_change(
    django_user_model: t.Type[RevelUser],
) -> None:
    """Only a new referral pins: an edit of an existing one leaves a transferred organization unpinned."""
    new_owner = _user(django_user_model, "new-owner")
    referral = _referral(django_user_model, new_owner, "PIN5")
    org = Organization.objects.create(name="Org", owner=_user(django_user_model, "creator"))
    Organization.objects.filter(pk=org.pk).update(owner=new_owner)  # an ownership change in the admin

    referral.revenue_share_percent = Decimal("15.00")
    referral.save()

    org.refresh_from_db()
    assert org.referral_id is None


def test_new_referral_does_not_pin_an_organization_that_changed_owner(
    django_user_model: t.Type[RevelUser],
) -> None:
    """A referral recorded later for the new owner does not pin a transferred org, but still pins one the user created."""
    creator = _user(django_user_model, "creator")
    new_owner = _user(django_user_model, "new-owner")
    transferred = Organization.objects.create(name="Transferred", owner=creator)
    OrganizationOwnershipTransfer.objects.create(
        organization=transferred,
        status=OwnershipTransferStatus.COMPLETED,
        from_user=creator,
        from_user_email=creator.email,
        recipient_email=new_owner.email,
        to_user=new_owner,
        previous_owner_role=OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF,
    )
    Organization.objects.filter(pk=transferred.pk).update(owner=new_owner)
    own = Organization.objects.create(name="Own", owner=new_owner)

    referral = _referral(django_user_model, new_owner, "PIN6")

    transferred.refresh_from_db()
    own.refresh_from_db()
    assert transferred.referral_id is None
    assert own.referral_id == referral.pk


@pytest.mark.parametrize("field", ["referred_user", "referral_code"])
def test_referral_admin_fixes_attribution_after_creation(field: str) -> None:
    """The referred user and the code are editable on the add form and read-only on the change form (#1669).

    The code decides the referrer, so a changed code would silently move the payee of every pinned organization.
    """
    from django.contrib.admin.sites import site
    from django.test import RequestFactory

    model_admin = site._registry[Referral]
    request = RequestFactory().get("/")

    assert field not in model_admin.get_readonly_fields(request, None)
    assert field in model_admin.get_readonly_fields(request, Referral())
