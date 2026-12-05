"""Schemas of the owner-driven ownership transfer flow (#1668)."""

from uuid import UUID

from ninja import Schema
from pydantic import AwareDatetime, EmailStr, Field

from events.exceptions import OwnershipTransferErrorCode
from events.models import OrganizationOwnershipTransfer, OwnershipTransferStatus


class OwnershipTransferStartSchema(Schema):
    """The owner starts a transfer. The password (and the TOTP code, when on) re-authenticate the owner."""

    recipient_email: EmailStr
    recipient_email_confirm: EmailStr
    previous_owner_role: OrganizationOwnershipTransfer.PreviousOwnerRole
    password: str
    otp: str | None = None
    acknowledge: bool


class OwnershipTransferTokenSchema(Schema):
    """The raw token of a link in an ownership transfer email."""

    token: str = Field(min_length=1, max_length=128)


class OwnershipTransferAcceptSchema(OwnershipTransferTokenSchema):
    """The recipient accepts the offer."""

    otp: str | None = None
    acknowledge: bool
    disconnect_integrations: bool = False


class OwnershipTransferOrganizationSchema(Schema):
    """The organization of a transfer."""

    id: UUID
    name: str
    slug: str


class OwnershipTransferSchema(Schema):
    """A transfer, as the owner or the recipient sees it. Admin and token data never appear here."""

    id: UUID
    organization: OwnershipTransferOrganizationSchema
    status: OwnershipTransferStatus
    recipient_email: str
    previous_owner_role: OrganizationOwnershipTransfer.PreviousOwnerRole
    disconnect_integrations: bool
    from_user: str | None = None
    created_at: AwareDatetime
    offered_at: AwareDatetime | None = None
    accepted_at: AwareDatetime | None = None
    completes_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None

    @staticmethod
    def resolve_from_user(obj: OrganizationOwnershipTransfer) -> str | None:
        """Show the previous owner's display name, or nothing once the account is gone."""
        return obj.from_user.display_name if obj.from_user is not None else None


class OwnershipTransferOfferOrganizationSchema(OwnershipTransferOrganizationSchema):
    """The organization an offer link is for."""

    logo: str | None = None


class OwnershipTransferOfferSchema(Schema):
    """What an offer link shows before the recipient signs in.

    No email address field is part of it. ``from_name`` is the previous owner's display name: the
    preferred name, the full name, or the username when the owner has no name (the username can be an address).
    """

    organization: OwnershipTransferOfferOrganizationSchema
    from_name: str | None = None
    previous_owner_role: OrganizationOwnershipTransfer.PreviousOwnerRole
    expires_at: AwareDatetime | None = None
    connected_integrations: list[str]

    @staticmethod
    def resolve_from_name(obj: OrganizationOwnershipTransfer) -> str | None:
        """Show the previous owner's display name."""
        return obj.from_user.display_name if obj.from_user is not None else None

    @staticmethod
    def resolve_connected_integrations(obj: OrganizationOwnershipTransfer) -> list[str]:
        """List the providers of the platforms the organization has connected."""
        return sorted({str(p) for p in obj.organization.platform_connections.values_list("provider", flat=True)})


class OwnershipTransferErrorSchema(Schema):
    """400 body of an ownership transfer step. ``code`` is stable; ``detail`` is translated.

    A refused permission check (not the owner, impersonated session) answers 403 with ``detail`` only, the declared
    API-wide shape. ``code: forbidden`` comes only when the owner changed during the request.
    """

    detail: str
    code: OwnershipTransferErrorCode
