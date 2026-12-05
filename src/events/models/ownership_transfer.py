"""Organization ownership transfer (#1668): the transfer row is the audit record of every owner change."""

import hashlib
import secrets
import typing as t

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from common.models import TimeStampedModel

from .organization import Organization


class OwnershipTransferStatus(models.TextChoices):
    """Lifecycle of a transfer. The first three are open; the rest are terminal."""

    PENDING_CONFIRMATION = "pending_confirmation", "Pending owner confirmation"
    OFFERED = "offered", "Offered to the recipient"
    ACCEPTED = "accepted", "Accepted, cooling-off"
    COMPLETED = "completed", "Completed"
    CANCELLED = "cancelled", "Cancelled"
    EXPIRED = "expired", "Expired"
    FAILED = "failed", "Failed"


OPEN_TRANSFER_STATUSES = (
    OwnershipTransferStatus.PENDING_CONFIRMATION,
    OwnershipTransferStatus.OFFERED,
    OwnershipTransferStatus.ACCEPTED,
)


def pending_integration_disconnects(organization_id: t.Any = None) -> "models.QuerySet[OrganizationOwnershipTransfer]":
    """Completed transfers that asked to disconnect integrations and have not done so yet.

    Args:
        organization_id: When given, only the transfers of this organization.
    """
    qs = OrganizationOwnershipTransfer.objects.filter(
        status=OwnershipTransferStatus.COMPLETED,
        disconnect_integrations=True,
        integrations_disconnected_at__isnull=True,
    )
    return qs.filter(organization_id=organization_id) if organization_id is not None else qs


class OrganizationOwnershipTransfer(TimeStampedModel):
    """One ownership transfer of one organization, from the start to its end (completed or not)."""

    class PreviousOwnerRole(models.TextChoices):
        STAY_STAFF = "stay_staff", "Stays as staff"
        LEAVE = "leave", "Leaves the organization"

    class EndedReason(models.TextChoices):
        OWNER = "owner", "Cancelled by the owner"
        RECIPIENT = "recipient", "Cancelled by the recipient"
        LINK = "link", "Cancelled from a notice link"
        ADMIN = "admin", "Cancelled by an administrator"
        ACCOUNT_DELETED = "account_deleted", "An account was deleted"
        SUPERSEDED = "superseded", "Replaced by an administrator transfer"
        RECHECK_FAILED = "recheck_failed", "A check failed at completion"
        EXPIRED = "expired", "Expired"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="ownership_transfers")
    status = models.CharField(max_length=32, choices=OwnershipTransferStatus.choices, db_index=True)
    from_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ownership_transfers_given",
    )
    from_user_email = models.EmailField(help_text="The previous owner's email when the transfer started.")
    recipient_email = models.EmailField(help_text="The address the offer goes to (lowercase).")
    to_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ownership_transfers_received",
    )
    previous_owner_role = models.CharField(max_length=16, choices=PreviousOwnerRole.choices)
    disconnect_integrations = models.BooleanField(default=False)
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ownership_transfers_initiated",
        help_text="The platform administrator who made the transfer, if any.",
    )
    admin_reason = models.TextField(blank=True)
    owner_acknowledged_at = models.DateTimeField(null=True, blank=True)
    recipient_acknowledged_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    offered_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    completes_at = models.DateTimeField(null=True, blank=True, db_index=True)
    accepted_notice_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the acceptance notice (the cooling-off warning) reached the previous owner. "
        "Completion waits for it.",
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ownership_transfers_ended",
    )
    ended_reason = models.CharField(max_length=32, choices=EndedReason.choices, blank=True)
    failure_code = models.CharField(max_length=64, blank=True, help_text="Which completion check failed.")
    pinned_referral_id = models.UUIDField(null=True, blank=True, help_text="Organization.referral at completion.")
    integrations_disconnected_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the platform connections of the organization were deleted after completion. "
        "Set once. It does not prove that the remote revoke worked.",
    )

    @property
    def from_address(self) -> str:
        """The previous owner's current address (the snapshot once the account is gone)."""
        return self.from_user.email if self.from_user else self.from_user_email

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(status__in=OPEN_TRANSFER_STATUSES),
                name="one_open_ownership_transfer_per_org",
            )
        ]

    def __str__(self) -> str:
        return f"{self.organization_id} ownership transfer ({self.status})"

    @property
    def is_open(self) -> bool:
        """Whether the transfer can still move forward or be cancelled."""
        return self.status in OPEN_TRANSFER_STATUSES


def hash_transfer_token(raw: str) -> str:
    """The stored form of a transfer token: sha256 hex of the raw token."""
    return hashlib.sha256(raw.encode()).hexdigest()


class OwnershipTransferToken(models.Model):
    """A single-use link token of a transfer. Only the sha256 hash is stored; the raw token is in one email."""

    class Purpose(models.TextChoices):
        CONFIRM = "confirm", "Owner confirmation"
        OFFER = "offer", "Offer to the recipient"
        CANCEL = "cancel", "Cancel link"

    id = models.BigAutoField(primary_key=True)
    transfer = models.ForeignKey(OrganizationOwnershipTransfer, on_delete=models.CASCADE, related_name="tokens")
    purpose = models.CharField(max_length=16, choices=Purpose.choices)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.transfer_id} {self.purpose} token"

    @classmethod
    def issue(cls, transfer: OrganizationOwnershipTransfer, purpose: str, lifetime: t.Any) -> str:
        """Store a new token for ``transfer`` and return the raw token (put it in the email, nowhere else)."""
        raw = secrets.token_urlsafe(32)
        cls.objects.create(
            transfer=transfer,
            purpose=purpose,
            token_hash=hash_transfer_token(raw),
            expires_at=timezone.now() + lifetime,
        )
        return raw
