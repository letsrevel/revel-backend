"""Erasing an account scrubs its address from the ownership transfer rows (#1668)."""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import EmailChange, RevelUser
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


def _move_address(user: RevelUser, new_email: str) -> str:
    """Change the address of ``user`` as a confirmed email change does, and return the address it left."""
    old_email = user.email
    now = timezone.now()
    EmailChange.objects.create(
        user=user, old_email=old_email, new_email=new_email, changed_at=now, expires_at=now + timedelta(days=2)
    )
    user.email = user.username = new_email
    user.save(update_fields=["email", "username"])
    return old_email


def test_former_address_held_by_another_account_keeps_that_accounts_rows(
    django_user_model: type[RevelUser],
) -> None:
    """A left a@x; C holds a@x now. Erasing A must not blank C's rows, linked or still unlinked (an open offer)."""
    leaver = _user(django_user_model, "te4_leaver")
    shared = _move_address(leaver, "te4_leaver_new@example.com")
    holder = _user(django_user_model, "te4_leaver")  # registers the freed address
    assert holder.email == shared
    owner = _user(django_user_model, "te4_owner")
    org = Organization.objects.create(name="Te4 Org", slug="te4-org", owner=owner)
    other = _user(django_user_model, "te4_other")
    other_org = Organization.objects.create(name="Te4 Other", slug="te4-other", owner=other)
    completed = _row(other_org, from_user=other, from_user_email=other.email, recipient_email=shared, to_user=holder)
    offered = _row(org, status=OwnershipTransferStatus.OFFERED, recipient_email=shared, to_user=None)

    delete_user_account(str(leaver.pk))

    completed.refresh_from_db()
    offered.refresh_from_db()
    assert completed.recipient_email == shared
    assert offered.recipient_email == shared


def test_former_address_on_an_unlinked_row_is_blanked_when_nobody_holds_it(
    django_user_model: type[RevelUser],
) -> None:
    """Negative control: the same unlinked offer is blanked when no other account holds the former address.

    It is also cancelled: an offer with a blanked address can never be accepted and would block a new start.
    """
    leaver = _user(django_user_model, "te5_leaver")
    shared = _move_address(leaver, "te5_leaver_new@example.com")
    owner = _user(django_user_model, "te5_owner")
    org = Organization.objects.create(name="Te5 Org", slug="te5-org", owner=owner)
    row = _row(org, status=OwnershipTransferStatus.OFFERED, recipient_email=shared, to_user=None)

    delete_user_account(str(leaver.pk))

    row.refresh_from_db()
    assert row.recipient_email == erased_placeholder_email(row.pk.hex)
    assert row.status == OwnershipTransferStatus.CANCELLED
    assert row.ended_reason == OrganizationOwnershipTransfer.EndedReason.ACCOUNT_DELETED
