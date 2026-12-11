"""The ownership transfer flow answers 4xx when a linked row is deleted concurrently (#1701)."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.http import Http404
from django.test import override_settings
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer, OwnershipTransferToken
from events.service.organization_service import ownership_transfer_flow as flow
from events.service.organization_service.ownership_transfer import OwnershipTransferError
from events.tests.test_ownership_transfer.flow_helpers import Status, make_org, make_transfer, make_user

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

Purpose = OwnershipTransferToken.Purpose
RECIPIENT_EMAIL = "tr_recipient@example.com"


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    """Switch the transfer feature on."""
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=True):
        yield


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    """The organization owner."""
    return make_user(django_user_model, "tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    """The user that the offer addresses."""
    return make_user(django_user_model, "tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    """An organization with an owner."""
    return make_org(owner)


@pytest.fixture
def offered(org: Organization) -> OrganizationOwnershipTransfer:
    """An open offer."""
    return make_transfer(org, Status.OFFERED, recipient_email=RECIPIENT_EMAIL)


@pytest.fixture
def offer_token(offered: OrganizationOwnershipTransfer) -> str:
    """The raw offer token."""
    return OwnershipTransferToken.issue(offered, Purpose.OFFER, timedelta(days=7))


def _accept(user: RevelUser, raw: str) -> OrganizationOwnershipTransfer:
    return flow.accept_offer(user, raw, otp=None, acknowledge=True, disconnect_integrations=False)


def test_accept_with_the_account_deleted_after_the_load_answers_403(
    recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    """The request signed in, then the account was deleted; the user lock finds no row."""
    RevelUser.objects.filter(pk=recipient.pk).delete()

    with pytest.raises(HttpError) as exc:
        _accept(recipient, offer_token)

    assert exc.value.status_code == 403
    assert exc.value.message == "This account is being deleted."


def test_accept_with_the_transfer_deleted_after_the_token_lookup_answers_invalid_link(
    org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    """The token lookup finds the offer; the organization delete takes the transfer before its organization is read."""
    real_manager = OrganizationOwnershipTransfer.objects
    manager = MagicMock(wraps=real_manager)

    def filter_after_delete(*args: t.Any, **kwargs: t.Any) -> t.Any:
        if kwargs == {"pk": offered.pk}:  # the organization read of _accept_locked
            Organization.objects.filter(pk=org.pk).delete()
        return real_manager.filter(*args, **kwargs)

    manager.filter.side_effect = filter_after_delete

    with patch.object(OrganizationOwnershipTransfer, "objects", manager), pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, offer_token)

    assert exc.value.code == "invalid_token"
    assert str(exc.value) == "This link is not valid any more."


def test_accept_with_the_organization_deleted_between_the_token_and_the_locks_answers_invalid_link(
    org: Organization, recipient: RevelUser, offered: OrganizationOwnershipTransfer, offer_token: str
) -> None:
    """The token lookup finds the offer; the organization delete (and the transfer with it) commits before the locks."""
    real_manager = RevelUser.objects
    manager = MagicMock(wraps=real_manager)

    def lock_after_delete(*args: t.Any, **kwargs: t.Any) -> t.Any:
        Organization.objects.filter(pk=org.pk).delete()
        return real_manager.select_for_update(*args, **kwargs)

    manager.select_for_update.side_effect = lock_after_delete

    with patch.object(RevelUser, "objects", manager), pytest.raises(OwnershipTransferError) as exc:
        _accept(recipient, offer_token)

    assert exc.value.code == "invalid_token"
    assert str(exc.value) == "This link is not valid any more."


def test_start_with_the_organization_deleted_after_the_load_answers_404(owner: RevelUser, org: Organization) -> None:
    """The caller keeps the stale organization; the organization lock finds the row gone."""
    Organization.objects.filter(pk=org.pk).delete()

    with pytest.raises(Http404):
        flow._start_locked(owner, org, RECIPIENT_EMAIL, OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF)  # noqa: SLF001

    assert not OrganizationOwnershipTransfer.objects.exists()
