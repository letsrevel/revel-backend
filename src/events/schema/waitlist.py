"""Schemas for the advanced waitlist admin surface."""

import datetime
from uuid import UUID

from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, Field

from accounts.schema import MinimalRevelUserSchema
from common.schema import OffsetBoundedDatetime
from events.models import WaitlistOffer


class WaitlistSettingsSchema(Schema):
    """Read view of an event's waitlist configuration."""

    waitlist_open: bool
    waitlist_time_window: datetime.timedelta | None
    waitlist_batch_size: int
    waitlist_cutoff_date: AwareDatetime | None
    waitlist_lottery_mode: bool


class WaitlistSettingsUpdateSchema(Schema):
    """Partial update payload for waitlist configuration."""

    waitlist_open: bool | None = None
    waitlist_time_window: datetime.timedelta | None = Field(
        default=None,
        description="How long an offer stays valid. ISO 8601 duration string (PT24H = 24 hours, P2D = 2 days).",
    )
    waitlist_batch_size: int | None = None
    waitlist_cutoff_date: OffsetBoundedDatetime | None = None
    waitlist_lottery_mode: bool | None = None


class WaitlistOfferSchema(ModelSchema):
    """Read view of a waitlist offer (admin)."""

    status: WaitlistOffer.WaitlistOfferStatus
    user: MinimalRevelUserSchema

    class Meta:
        model = WaitlistOffer
        fields = [
            "id",
            "event",
            "status",
            "expires_at",
            "claimed_at",
            "notified_at",
            "batch_id",
            "is_cutoff_batch",
        ]


class WaitlistOfferReactivateSchema(Schema):
    """Optional body for reactivating an expired/revoked offer.

    When ``expires_at`` is omitted, the controller computes a new expiry of
    ``now + event.waitlist_time_window``.
    """

    expires_at: OffsetBoundedDatetime | None = None


class WaitlistOfferCreateSchema(Schema):
    """Payload for manually creating a waitlist offer for an existing entry.

    ``expires_at`` defaults to ``now + event.waitlist_time_window`` when omitted.
    """

    waitlist_entry_id: UUID
    expires_at: OffsetBoundedDatetime | None = None
