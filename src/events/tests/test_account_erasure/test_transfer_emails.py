"""Erasing an account scrubs its address from the ownership transfer rows (#1668)."""

import pytest

from accounts.models import RevelUser
from accounts.tasks import delete_user_account
from common.email_backend import erased_placeholder_email
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

pytestmark = pytest.mark.django_db

Role = OrganizationOwnershipTransfer.PreviousOwnerRole


def _user(model: type[RevelUser], name: str, **extra: object) -> RevelUser:
    extra.setdefault("email_verified", True)
    return model.objects.create_user(
        username=f"{name}@example.com", email=f"{name}@example.com", password="pw-x-1", **extra
    )


def _row(org: Organization, **fields: object) -> OrganizationOwnershipTransfer:
    defaults: dict[str, object] = {
        "organization": org,
        "status": OwnershipTransferStatus.COMPLETED,
        "from_user": org.owner,
        "from_user_email": org.owner.email,
        "previous_owner_role": Role.LEAVE,
    }
    defaults.update(fields)
    return OrganizationOwnershipTransfer.objects.create(**defaults)


def test_erased_previous_owner_loses_the_address_on_the_row(django_user_model: type[RevelUser]) -> None:
    owner = _user(django_user_model, "te_owner")
    recipient = _user(django_user_model, "te_recipient")
    org = Organization.objects.create(name="Te Org", slug="te-org", owner=recipient)
    row = _row(org, from_user=owner, from_user_email=owner.email, recipient_email=recipient.email, to_user=recipient)

    delete_user_account(str(owner.pk))

    row.refresh_from_db()
    assert row.from_user_email == erased_placeholder_email(row.pk.hex)
    assert row.recipient_email == recipient.email


def test_erased_recipient_loses_the_address_on_the_row(django_user_model: type[RevelUser]) -> None:
    owner = _user(django_user_model, "te2_owner")
    recipient = _user(django_user_model, "te2_recipient")
    org = Organization.objects.create(name="Te2 Org", slug="te2-org", owner=owner)
    row = _row(org, recipient_email=recipient.email, to_user=recipient)

    delete_user_account(str(recipient.pk))

    row.refresh_from_db()
    assert row.recipient_email == erased_placeholder_email(row.pk.hex)
    assert row.from_user_email == owner.email


def test_unverified_account_at_the_address_does_not_blank_the_row(django_user_model: type[RevelUser]) -> None:
    owner = _user(django_user_model, "te3_owner")
    squatter = _user(django_user_model, "te3_squatter", email_verified=False)
    org = Organization.objects.create(name="Te3 Org", slug="te3-org", owner=owner)
    row = _row(org, recipient_email=squatter.email, to_user=None)

    delete_user_account(str(squatter.pk))

    row.refresh_from_db()
    assert row.recipient_email == squatter.email
