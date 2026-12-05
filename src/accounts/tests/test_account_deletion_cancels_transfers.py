"""Deleting an account ends the open ownership transfers it takes part in (#1668)."""

import typing as t
from datetime import timedelta

import pytest
from django.conf import settings
from django.utils import timezone

from accounts import schema
from accounts.jwt import create_token
from accounts.models import RevelUser
from accounts.service import account as account_service
from accounts.tasks import delete_user_account
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferStatus

pytestmark = pytest.mark.django_db

Status = OwnershipTransferStatus
Ended = OrganizationOwnershipTransfer.EndedReason


def _user(model: type[RevelUser], name: str) -> RevelUser:
    return model.objects.create_user(
        username=f"{name}@example.com", email=f"{name}@example.com", password="pw-del-12345", email_verified=True
    )


def _deletion_token(user: RevelUser) -> str:
    payload = schema.DeleteAccountJWTPayloadSchema(
        user_id=user.id, email=user.email, exp=timezone.now() + settings.VERIFY_TOKEN_LIFETIME
    )
    return create_token(payload.model_dump(mode="json"), settings.SECRET_KEY, settings.JWT_ALGORITHM)


def _transfer(org: Organization, status: str, recipient: RevelUser, **fields: t.Any) -> OrganizationOwnershipTransfer:
    return OrganizationOwnershipTransfer.objects.create(
        organization=org,
        status=status,
        from_user=org.owner,
        from_user_email=org.owner.email,
        recipient_email=recipient.email.lower(),
        previous_owner_role=OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF,
        expires_at=timezone.now() + timedelta(days=7),
        **fields,
    )


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return _user(django_user_model, "del_tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return _user(django_user_model, "del_tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Del Transfer Org", slug="del-transfer-org", owner=owner)


def _other_org_transfer(django_user_model: type[RevelUser]) -> OrganizationOwnershipTransfer:
    other_owner = _user(django_user_model, "del_tr_other_owner")
    other_recipient = _user(django_user_model, "del_tr_other_recipient")
    other_org = Organization.objects.create(name="Unrelated", slug="del-unrelated", owner=other_owner)
    return _transfer(other_org, Status.OFFERED, other_recipient)


def test_deleting_an_accepted_recipient_cancels_the_transfer(
    org: Organization, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    transfer = _transfer(
        org,
        Status.ACCEPTED,
        recipient,
        to_user=recipient,
        accepted_at=timezone.now(),
        completes_at=timezone.now() + timedelta(hours=48),
    )
    unrelated = _other_org_transfer(django_user_model)

    account_service.confirm_account_deletion(_deletion_token(recipient))

    transfer.refresh_from_db()
    assert transfer.status == Status.CANCELLED
    assert transfer.ended_reason == Ended.ACCOUNT_DELETED
    unrelated.refresh_from_db()
    assert unrelated.status == Status.OFFERED


def test_deleting_the_account_of_an_offered_address_cancels_the_transfer(
    org: Organization, recipient: RevelUser
) -> None:
    transfer = _transfer(org, Status.OFFERED, recipient)

    account_service.confirm_account_deletion(_deletion_token(recipient))

    transfer.refresh_from_db()
    assert transfer.status == Status.CANCELLED
    assert transfer.ended_reason == Ended.ACCOUNT_DELETED


def test_deleting_an_unverified_account_at_the_offered_address_leaves_the_offer_open(
    org: Organization, django_user_model: type[RevelUser]
) -> None:
    """An unverified signup at the offered address never proved it; deleting it must not cancel the offer.

    The test above is the positive control: the same row is cancelled when the account is verified.
    """
    squatter = django_user_model.objects.create_user(
        username="del_tr_squat@example.com", email="del_tr_squat@example.com", password="pw-del-12345"
    )
    assert not squatter.email_verified
    transfer = _transfer(org, Status.OFFERED, squatter)

    delete_user_account(str(squatter.pk))

    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED
    assert transfer.recipient_email == "del_tr_squat@example.com"


def test_deleting_an_unrelated_account_leaves_open_transfers_alone(
    org: Organization, recipient: RevelUser, django_user_model: type[RevelUser]
) -> None:
    """Control: the same transfer, with a different account deleted, stays open."""
    transfer = _transfer(org, Status.OFFERED, recipient)
    bystander = _user(django_user_model, "del_tr_bystander")

    account_service.confirm_account_deletion(_deletion_token(bystander))

    transfer.refresh_from_db()
    assert transfer.status == Status.OFFERED
    assert transfer.ended_reason == ""


def test_admin_style_deletion_of_an_accepted_recipient_cancels_the_transfer(
    org: Organization, recipient: RevelUser
) -> None:
    """The admin path runs the deletion task without the self-service confirm; it must end the transfer too."""
    transfer = _transfer(
        org,
        Status.ACCEPTED,
        recipient,
        to_user=recipient,
        accepted_at=timezone.now(),
        completes_at=timezone.now() + timedelta(hours=48),
    )

    delete_user_account(str(recipient.pk))

    assert not RevelUser.objects.filter(pk=recipient.pk).exists()
    transfer.refresh_from_db()
    assert transfer.status == Status.CANCELLED
    assert transfer.ended_reason == Ended.ACCOUNT_DELETED
