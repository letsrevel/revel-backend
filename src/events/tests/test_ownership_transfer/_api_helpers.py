"""Shared helpers of the ownership transfer API tests (#1668)."""

import typing as t
from datetime import timedelta

from django.test import Client
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.jwt import create_impersonation_access_token
from accounts.models import RevelUser
from accounts.service.impersonation import create_impersonation_request
from events.models import (
    Organization,
    OrganizationOwnershipTransfer,
    OwnershipTransferStatus,
    OwnershipTransferToken,
)

Purpose = OwnershipTransferToken.Purpose


def client_for(user: RevelUser) -> Client:
    """A client with a normal session access token."""
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def impersonated_client_for(user: RevelUser, admin: RevelUser) -> Client:
    """A client with an impersonation access token for ``user``."""
    _token, log = create_impersonation_request(admin=admin, target=user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {create_impersonation_access_token(user, admin, str(log.id))}")


def post(client: Client, path: str, body: dict[str, t.Any] | None = None) -> t.Any:
    """POST JSON (an empty body is still sent as JSON)."""
    return client.post(path, data=body or {}, content_type="application/json")


def make_transfer(
    organization: Organization,
    owner: RevelUser,
    *,
    status: str = OwnershipTransferStatus.PENDING_CONFIRMATION,
    recipient_email: str = "recipient@example.com",
    to_user: RevelUser | None = None,
) -> OrganizationOwnershipTransfer:
    """Create a transfer row directly, in the given state."""
    now = timezone.now()
    return OrganizationOwnershipTransfer.objects.create(
        organization=organization,
        status=status,
        from_user=owner,
        from_user_email=owner.email,
        recipient_email=recipient_email,
        to_user=to_user,
        previous_owner_role=OrganizationOwnershipTransfer.PreviousOwnerRole.STAY_STAFF,
        admin_reason="internal reason",
        offered_at=now if status != OwnershipTransferStatus.PENDING_CONFIRMATION else None,
        expires_at=now + timedelta(days=1),
    )


def issue(transfer: OrganizationOwnershipTransfer, purpose: str) -> str:
    """Issue a raw link token for ``transfer``."""
    return OwnershipTransferToken.issue(transfer, purpose, timedelta(hours=1))
