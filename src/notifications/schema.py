"""Schemas for notification API."""

import typing as t
from datetime import datetime, time
from uuid import UUID, uuid4

from django.conf import settings
from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, EmailStr, Field, field_serializer, field_validator

from accounts.schema import UnsubscribeJWTPayloadSchema
from notifications.enums import NotificationType
from notifications.models import EmailSuppression, NotificationPreference
from notifications.service.email_policy import suppression_for

ChannelType = t.Literal["in_app", "email", "telegram"]


class NotificationTypeSettings(Schema):
    """Settings for a specific notification type.

    Attributes:
        enabled: Whether this notification type is enabled (default: True)
        channels: List of channels to use for this type (default: [] = use global channels)
    """

    enabled: bool = True
    channels: list[ChannelType] = Field(default_factory=list, max_length=3)


class NotificationSchema(Schema):
    """Schema for notification response."""

    id: UUID
    notification_type: NotificationType
    title: str
    body: str
    context: dict[str, t.Any]
    read_at: datetime | None
    created_at: datetime


class UnreadCountSchema(Schema):
    """Schema for unread count response."""

    count: int


class MarkReadResponseSchema(Schema):
    """Schema for mark read/unread responses."""

    success: bool


class EmailSuppressionStatusSchema(Schema):
    """Why and since when Revel stopped emailing the user's address (#1038).

    Provider detail, source and the triggering organization are deliberately omitted.
    """

    reason: EmailSuppression.Reason
    since: AwareDatetime


class NotificationPreferenceSchema(ModelSchema):
    """Schema for notification preferences."""

    # Only declare fields that need special handling (enum/type conversion)
    digest_frequency: str
    digest_send_time: time
    enabled_channels: list[ChannelType]
    notification_type_settings: dict[NotificationType, NotificationTypeSettings]
    # Read-only: change via PUT/DELETE /notification-preferences/muted-organizations/{id} (#1031).
    muted_organization_ids: list[UUID]
    # Read-only; null when email to the user's address is not suppressed (#1038).
    email_suppression: EmailSuppressionStatusSchema | None

    class Meta:
        model = NotificationPreference
        fields = [
            "silence_all_notifications",
            "enabled_channels",
            "digest_frequency",
            "digest_send_time",
            "event_reminders_enabled",
            "notification_type_settings",
        ]

    @staticmethod
    def resolve_muted_organization_ids(obj: NotificationPreference) -> list[UUID]:
        """Organizations whose announcements the user muted."""
        return list(obj.muted_organizations.values_list("id", flat=True))

    @staticmethod
    def resolve_email_suppression(obj: NotificationPreference) -> EmailSuppressionStatusSchema | None:
        """The suppression blocking mail to the user's address (invitation opt-outs excluded)."""
        row = suppression_for(obj.user.email) if obj.user.email else None
        return (
            EmailSuppressionStatusSchema(reason=EmailSuppression.Reason(row.reason), since=row.updated_at)
            if row
            else None
        )


class UpdateNotificationPreferenceSchema(Schema):
    """Schema for updating notification preferences."""

    # Omitted keys stay unset (the controller uses exclude_unset); an explicit null is a 422,
    # because every one of these columns is NOT NULL (#1926).
    silence_all_notifications: bool = False
    enabled_channels: list[ChannelType] = Field(default_factory=list, max_length=3)
    digest_frequency: str = "immediate"
    digest_send_time: time = time(9, 0)
    event_reminders_enabled: bool = True
    notification_type_settings: dict[str, NotificationTypeSettings] = Field(default_factory=dict)

    @field_validator("enabled_channels")
    @classmethod
    def validate_unique_channels(cls, v: list[ChannelType]) -> list[ChannelType]:
        """Ensure all channel types are unique."""
        if len(v) != len(set(v)):
            raise ValueError("All channel types must be unique")
        return v

    @field_validator("digest_send_time")
    @classmethod
    def reject_timezone_in_send_time(cls, v: time) -> time:
        """Refuse an offset: the column is a naive local time and cannot serialize a tz-aware value (#1928)."""
        if v.tzinfo is not None:
            raise ValueError("digest_send_time must not include a timezone offset")
        return v


class UnsubscribeSchema(Schema):
    """Schema for unsubscribing from notifications via email link."""

    token: str
    preferences: UpdateNotificationPreferenceSchema


class OneClickUnsubscribePayload(UnsubscribeJWTPayloadSchema):
    """Unsubscribe token, optionally scoped to a notification type and organization.

    Keeps ``type="unsubscribe"`` so the frontend preferences page accepts it unchanged.
    One-click effect: ORG_ANNOUNCEMENT + organization → mute that org; another type →
    stop emailing that type; no type (digest) → stop email altogether.
    """

    notification_type: NotificationType | None = None
    organization_id: UUID | None = None


class EmailOptOutJWTPayloadSchema(Schema):
    """Opt-out token for cold mail (pending invitations) to an address with no account."""

    type: t.Literal["email_opt_out"] = "email_opt_out"
    email: EmailStr
    organization_id: UUID | None = None
    exp: AwareDatetime
    jti: str = Field(default_factory=lambda: str(uuid4()))
    aud: str = Field(default_factory=lambda: settings.JWT_AUDIENCE)

    @field_serializer("exp")
    def serialize_exp(self, value: datetime) -> int:
        """Serialize the expiry datetime to a Unix timestamp."""
        return int(value.timestamp())
