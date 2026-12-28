"""Invitation and event token schemas."""

import typing as t
from uuid import UUID

from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, EmailStr, Field, StringConstraints

from accounts.schema import MinimalRevelUserSchema
from common.schema import OffsetBoundedDatetime, OneToOneFiftyString
from events import models

from .event import EventInListSchema
from .mixins import get_image_field_url
from .staff_view_user import StaffViewUserSchema, resolve_staff_view_user
from .ticket import TicketTierSchema


class InvitationBaseSchema(Schema):
    waives_questionnaire: bool = False
    waives_purchase: bool = False
    overrides_max_attendees: bool = False
    waives_membership_required: bool = False
    waives_rsvp_deadline: bool = False
    waives_apply_deadline: bool = False
    custom_message: str | None = None


class DirectInvitationCreateSchema(InvitationBaseSchema):
    """Schema for creating direct invitations to events.

    Note: Notifications are sent automatically via Django signals when invitations are created.
    """

    emails: list[EmailStr] = Field(..., min_length=1, max_length=500, description="List of email addresses to invite")
    tier_ids: list[UUID] = Field(default_factory=list, description="Ticket tiers to assign to invitations")


class DirectInvitationResponseSchema(Schema):
    """Response schema for direct invitation creation."""

    created_invitations: int = Field(..., description="Number of EventInvitation objects created")
    pending_invitations: int = Field(..., description="Number of PendingEventInvitation objects created")
    total_invited: int = Field(..., description="Total number of users invited")


class EventInvitationListSchema(Schema):
    """Schema for listing EventInvitation objects."""

    id: UUID
    user: StaffViewUserSchema
    tiers: list[TicketTierSchema] = Field(default_factory=list)
    waives_questionnaire: bool
    waives_purchase: bool
    overrides_max_attendees: bool
    waives_membership_required: bool
    waives_rsvp_deadline: bool
    waives_apply_deadline: bool
    custom_message: str | None = None
    created_at: AwareDatetime

    @staticmethod
    def resolve_user(obj: models.EventInvitation) -> StaffViewUserSchema:
        """Mask the account unless it acted toward the organization (``holder_known`` annotation)."""
        return resolve_staff_view_user(obj, lambda o: o.event.organization_id)


class MyEventInvitationSchema(Schema):
    """Schema for listing user's own EventInvitation objects with event details."""

    id: UUID
    event: EventInListSchema
    tiers: list[TicketTierSchema] = Field(default_factory=list)
    waives_questionnaire: bool
    waives_purchase: bool
    overrides_max_attendees: bool
    waives_membership_required: bool
    waives_rsvp_deadline: bool
    waives_apply_deadline: bool
    custom_message: str | None = None
    created_at: AwareDatetime


class PendingEventInvitationListSchema(Schema):
    """Schema for listing PendingEventInvitation objects."""

    id: UUID
    email: str
    tiers: list[TicketTierSchema] = Field(default_factory=list)
    waives_questionnaire: bool
    waives_purchase: bool
    overrides_max_attendees: bool
    waives_membership_required: bool
    waives_rsvp_deadline: bool
    waives_apply_deadline: bool
    custom_message: str | None = None
    created_at: AwareDatetime


class EventInvitationRequestCreateSchema(Schema):
    message: t.Annotated[str, StringConstraints(max_length=500, strip_whitespace=True)] | None = None


class EventInvitationRequestSchema(ModelSchema):
    user: MinimalRevelUserSchema
    event: EventInListSchema

    class Meta:
        model = models.EventInvitationRequest
        fields = ["id", "message", "status", "created_at"]


class EventInvitationRequestInternalSchema(EventInvitationRequestSchema):
    decided_by: MinimalRevelUserSchema | None = None


class EventTokenPreviewSchema(ModelSchema):
    """Token preview for the unauthenticated pre-claim page: the token details without the issuer."""

    ticket_tiers: list[TicketTierSchema] = Field(default_factory=list)
    # Additive, public-safe event details so the pre-claim token preview (unauthenticated)
    # can render which event the invitee is joining without a second lookup.
    # ``event`` stays a bare UUID to keep the event-admin token list contract unchanged.
    event_name: str
    event_slug: str
    organization_slug: str
    event_start: AwareDatetime
    event_cover_url: str | None = None

    class Meta:
        model = models.EventToken
        fields = [
            "id",
            "name",
            "event",
            "expires_at",
            "uses",
            "max_uses",
            "grants_invitation",
            "invitation_payload",
            "created_at",
        ]

    @staticmethod
    def resolve_event_name(obj: models.EventToken) -> str:
        """Return the token's event name."""
        return obj.event.name

    @staticmethod
    def resolve_event_slug(obj: models.EventToken) -> str:
        """Return the token's event slug."""
        return obj.event.slug

    @staticmethod
    def resolve_organization_slug(obj: models.EventToken) -> str:
        """Return the slug of the event's organization (for FE navigation)."""
        return obj.event.organization.slug

    @staticmethod
    def resolve_event_start(obj: models.EventToken) -> AwareDatetime:
        """Return the event start time."""
        return obj.event.start

    @staticmethod
    def resolve_event_cover_url(obj: models.EventToken) -> str | None:
        """Return the event's social cover-art URL, if any (public, unsigned)."""
        return get_image_field_url(obj.event, "cover_art_social")


class EventTokenSchema(EventTokenPreviewSchema):
    """Token details for admin routes: the preview fields plus the issuer."""

    issuer: UUID

    @staticmethod
    def resolve_issuer(obj: models.EventToken) -> UUID:
        """Return the id of the user who issued the token."""
        return obj.issuer_id


class EventTokenRejectionSchema(Schema):
    """Returned with 410 Gone when an event token exists but is no longer servable.

    Lets the unauthenticated pre-claim page tell "expired" from "used up" and still
    render which event the dead link pointed at.
    """

    message: str
    reason: t.Literal["expired", "used_up"]
    event_id: UUID
    event_name: str
    event_slug: str
    organization_slug: str


class EventTokenBaseSchema(Schema):
    name: OneToOneFiftyString | None = None
    max_uses: int = 1
    grants_invitation: bool = False
    invitation_payload: InvitationBaseSchema | None = None
    ticket_tier_ids: list[UUID] = Field(default_factory=list, description="Ticket tiers to assign when claiming")


class EventTokenCreateSchema(EventTokenBaseSchema):
    duration: int = Field(
        default=24 * 60, ge=0, le=10 * 365 * 24 * 60, description="Minutes until expiry (max 10 years); 0 = never."
    )


class EventTokenUpdateSchema(EventTokenBaseSchema):
    expires_at: OffsetBoundedDatetime | None = None
