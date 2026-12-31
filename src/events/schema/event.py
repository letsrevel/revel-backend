"""Event-related schemas."""

import typing as t
from uuid import UUID

from annotated_types import Len
from django.utils.translation import gettext as _
from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, field_validator

from accounts.models import RevelUser
from common.schema import (
    OffsetBoundedDatetime,
    OneToOneFiftyString,
    OneToSixtyFourString,
    ProfilePictureSchemaMixin,
    StrippedString,
    validate_country_code,
    viewer_from_context,
)
from events.compliance import AttendeeInvoicingCapability, PaymentChannelCapability
from events.compliance.enforcement import event_compliance
from events.models import Event, Organization, ResourceVisibility
from events.utils.check_in_window import DEFAULT_CHECK_IN_LEAD_MINUTES, MAX_CHECK_IN_LEAD_MINUTES
from events.utils.faq import FaqEntries, FaqEntry
from events.utils.schedule import EventScheduleSession
from events.utils.visibility_settings import EventVisibilitySettings
from geo.schema import CitySchema
from webhooks.service.attendee_names import organization_shares_attendee_names

from .checkbox import CheckboxesEditSchema, CheckboxSchema
from .event_series import MinimalEventSeriesSchema
from .mixins import CityEditMixin, LogoCoverArtThumbnailMixin, TaggableSchemaMixin
from .org_visibility import ORG_VISIBILITY_DESCRIPTION, TargetOrgVisibility
from .organization import ComplianceNoticeSchema, MinimalOrganizationSchema, compliance_notices
from .venue import VenueSchema

# Re-export the pydantic settings model as the API schema (single source of truth),
# mirroring EventScheduleSessionSchema below and RefundPolicySchema in schema/ticket.py.
EventVisibilitySettingsSchema = EventVisibilitySettings


class SeriesPassLinkInputSchema(Schema):
    """One (series pass, tier) pair to link when creating/editing an event."""

    series_pass_id: UUID
    tier_id: UUID


class EventEditSchema(CityEditMixin, CheckboxesEditSchema):
    name: OneToOneFiftyString | None = None
    description: StrippedString | None = None
    event_type: Event.EventType | None = None
    visibility: Event.Visibility | None = None
    org_visibility: TargetOrgVisibility = Field(default=None, description=ORG_VISIBILITY_DESCRIPTION)
    invitation_message: StrippedString | None = Field(None, description="Invitation message")
    max_attendees: int = 0
    max_tickets_per_user: int | None = Field(None, description="Max tickets per user (null = unlimited)")
    waitlist_open: bool = False
    start: OffsetBoundedDatetime | None = None
    end: OffsetBoundedDatetime | None = None
    is_open_ended: bool = False
    rsvp_before: OffsetBoundedDatetime | None = Field(
        None, description="RSVP deadline for events that do not require tickets"
    )
    check_in_starts_at: OffsetBoundedDatetime | None = Field(
        None, description="When check-in opens for this event. Null = `check_in_lead_minutes` before the start."
    )
    check_in_lead_minutes: int = Field(
        DEFAULT_CHECK_IN_LEAD_MINUTES,
        ge=0,
        le=MAX_CHECK_IN_LEAD_MINUTES,
        description="Minutes before the event start when check-in opens (60 = 1 hour). Used only when "
        "`check_in_starts_at` is null.",
    )
    check_in_ends_at: OffsetBoundedDatetime | None = Field(None, description="When check-in closes for this event")
    requires_full_profile: bool = False
    event_series_id: UUID | None = None
    venue_id: UUID | None = None
    potluck_open: bool = False
    accept_invitation_requests: bool = False
    accept_rsvp_notes: bool = False
    apply_before: OffsetBoundedDatetime | None = Field(
        None, description="Deadline for submitting invitation requests or questionnaires"
    )
    can_attend_without_login: bool = False
    accept_guest_questionnaires: bool = Field(
        default=False,
        description="Guests without an account can answer the admission questionnaires. "
        "Needs `can_attend_without_login`.",
    )
    # Defaults to True, matching the model, so clients that omit it never
    # silently relax the holder-name requirement on an existing event.
    require_ticket_names: bool = True
    # Merged, not replaced, on edit: sending one toggle leaves the others at
    # their stored values (see ``build_visibility_settings_update``). Omitting a
    # toggle means "no change", exactly like omitting any other field here.
    visibility_settings: EventVisibilitySettingsSchema = Field(default_factory=EventVisibilitySettingsSchema)
    series_pass_links: list[SeriesPassLinkInputSchema] | None = None
    is_virtual: bool = False
    vat_country_code: str = Field(
        "",
        max_length=2,
        description="Explicit VAT country override (ISO 3166-1 alpha-2). Empty = derived from "
        "the venue/event city, falling back to the organization's VAT country.",
    )

    @field_validator("vat_country_code")
    @classmethod
    def validate_vat_country_code(cls, v: str) -> str:
        """Validate ISO 3166-1 alpha-2 country code (stored uppercase) or allow empty."""
        return (validate_country_code(v) or "").upper()


class EventCreateSchema(EventEditSchema):
    name: OneToOneFiftyString
    start: OffsetBoundedDatetime
    requires_ticket: bool = False
    # Status is settable only at create time; the generic edit PUT must not
    # change status — transitions go through the ``manage_event``-gated
    # ``update_event_status`` endpoint, which also runs the refund/waitlist
    # safety logic. Mirrors ``TemplateEditSchema`` excluding status.
    status: Event.EventStatus = Event.EventStatus.DRAFT


# Re-export the pydantic session model as the API schema (single source of truth),
# mirroring RefundPolicySchema = RefundPolicy in schema/ticket.py.
EventScheduleSessionSchema = EventScheduleSession


class EventScheduleUpdateSchema(Schema):
    """Full-array replace payload for an event's schedule.

    ``sessions`` is required, so a body that forgets it is a 422, not an empty list. Send ``[]`` to clear.
    """

    sessions: t.Annotated[list[EventScheduleSessionSchema], Len(max_length=200)]


# Re-export the pydantic FAQ entry as the API schema (single source of truth), like the schedule session above.
FaqEntrySchema = FaqEntry


class FaqUpdateSchema(Schema):
    """Full-array replace payload for the FAQ list of an event, an event series or an organization.

    ``entries`` is required, so a body that forgets it is a 422, not an empty list. Send ``[]`` to clear.
    """

    entries: FaqEntries


class EventDuplicateSchema(Schema):
    """Schema for duplicating an event."""

    name: OneToOneFiftyString
    start: OffsetBoundedDatetime


# Slug must be lowercase alphanumeric with hyphens, 1-255 chars
SlugString = t.Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]


class EventEditSlugSchema(Schema):
    """Schema for editing an event's slug."""

    slug: SlugString


class EventStatusUpdatePayload(Schema):
    """Optional body for the update-status endpoint.

    ``cancellation_reason`` is honored only when transitioning to CANCELLED;
    it is silently ignored for every other target status. ``refund_tickets=True``
    is only valid alongside a transition to CANCELLED — the endpoint rejects it
    with 400 for every other target status, rather than ignoring it.
    """

    cancellation_reason: StrippedString | None = Field(default=None, max_length=1000)
    refund_tickets: bool = Field(
        default=False,
        description="Only valid when the target status is 'cancelled': cancel every ticket "
        "and refund online payments in the background. Irreversible.",
    )
    org_visibility: TargetOrgVisibility = Field(default=None, description=ORG_VISIBILITY_DESCRIPTION)


class EventBaseSchema(TaggableSchemaMixin, LogoCoverArtThumbnailMixin):
    id: UUID
    event_type: Event.EventType
    visibility: Event.Visibility
    organization: MinimalOrganizationSchema
    status: Event.EventStatus
    event_series: MinimalEventSeriesSchema | None = None
    venue: VenueSchema | None = None
    name: str
    slug: str
    description: str | None = None
    invitation_message: str | None = None
    max_attendees: int | None = 0
    max_tickets_per_user: int | None = None
    waitlist_open: bool | None = None
    start: AwareDatetime
    end: AwareDatetime
    is_open_ended: bool = False
    timezone: str
    rsvp_before: AwareDatetime | None = None
    logo: str | None = None
    cover_art: str | None = None
    requires_ticket: bool
    requires_full_profile: bool
    potluck_open: bool
    attendee_count: int | None = None
    is_full: bool = False
    visibility_settings: EventVisibilitySettingsSchema = Field(default_factory=EventVisibilitySettingsSchema)
    accept_invitation_requests: bool
    accept_rsvp_notes: bool
    apply_before: AwareDatetime | None = None
    can_attend_without_login: bool
    accept_guest_questionnaires: bool
    require_ticket_names: bool
    is_virtual: bool = False
    # Recurring-series fields. Included in the base schema so list views can
    # show series context (e.g. occurrence position). ``is_template`` is
    # always ``False`` in user-facing responses because ``Event.objects.for_user()``
    # filters ``is_template=False``; it is kept here for schema completeness
    # and superuser/admin tooling that may bypass ``for_user()``.
    is_template: bool = False
    is_modified: bool = False
    occurrence_index: int | None = None
    updated_at: AwareDatetime | None = None
    created_at: AwareDatetime | None = None
    seats_held: int | None = 0
    is_bookmarked: bool = False
    cancellation_reason: str | None = None

    @staticmethod
    def resolve_timezone(obj: "Event") -> str:
        """Expose the event's IANA timezone (e.g. ``Europe/Vienna``).

        Mirrors the timezone the backend uses to format emails/notifications
        (``get_event_timezone``), derived from the event's city with a UTC
        fallback. The frontend renders the abbreviation/offset from this.
        """
        from events.utils import get_event_timezone

        return str(get_event_timezone(obj))

    @staticmethod
    def resolve_cancellation_reason(obj: "Event", context: t.Any) -> str | None:
        """Surface the organizer's cancellation reason to attendees only.

        The DB stores an empty string by default; the API contract prefers
        ``null`` so the frontend only renders the reason when one was set. The
        reason is only disclosed to users who were actually attending (ticket or
        confirmed RSVP) plus the event's staff/owners — mirroring address
        visibility. Empty reasons short-circuit before any access query, so the
        common non-cancelled list case incurs no extra lookups.
        """
        if not obj.cancellation_reason:
            return None
        user = context["request"].user
        if obj.can_user_see_cancellation_reason(user):
            return obj.cancellation_reason
        return None

    @staticmethod
    def resolve_is_bookmarked(obj: "Event", context: t.Any) -> bool:
        """Whether the current user has bookmarked this event.

        Reads the ``user_has_bookmarked`` annotation when present (set by
        ``EventQuerySet.with_user_bookmark`` on list/detail querysets). Falls
        back to a direct lookup for callers that haven't annotated.
        """
        annotated = getattr(obj, "user_has_bookmarked", None)
        if annotated is not None:
            return bool(annotated)

        from events.models import EventBookmark

        user = context["request"].user
        return user.is_authenticated and EventBookmark.objects.filter(user=user, event=obj).exists()

    @staticmethod
    def resolve_attendee_count(obj: "Event", context: t.Any) -> int | None:
        """Disclose the confirmed-attendee count only when the event allows it.

        Returns ``None`` when ``visibility_settings.show_attendee_count`` is off
        and the viewer is not privileged (org owner/staff, Django staff). The
        always-public ``is_full`` boolean covers the sold-out case for the
        frontend without disclosing the exact number.
        """
        user = viewer_from_context(context)
        return obj.attendee_count if obj.can_user_see_attendee_count(user) else None

    @staticmethod
    def resolve_max_attendees(obj: "Event", context: t.Any) -> int | None:
        """Disclose the configured capacity only when the event allows it.

        Returns ``None`` when ``visibility_settings.show_capacity`` is off and
        the viewer is not privileged. ``0`` still means "uncapped"; ``None`` now
        means "not disclosed", so clients must distinguish the two.
        """
        user = viewer_from_context(context)
        return obj.max_attendees if obj.can_user_see_capacity(user) else None

    @staticmethod
    def resolve_seats_held(obj: "Event", context: t.Any) -> int | None:
        """Count pending unexpired non-cutoff waitlist offers (reserved seats).

        Gated by ``visibility_settings.show_capacity`` — held seats are a
        capacity figure and combining them with ``max_attendees`` would leak
        spots-left. Returns ``None`` when the viewer may not see capacity; the
        gate short-circuits before any query.

        Reads from the ``pending_waitlist_offer_count`` annotation when available
        (set by ``EligibilityService.__init__`` and any queryset that opts into it).
        Falls back to a direct COUNT query for callers that haven't annotated.
        """
        if not obj.can_user_see_capacity(viewer_from_context(context)):
            return None

        annotated = getattr(obj, "pending_waitlist_offer_count", None)
        if annotated is not None:
            return int(annotated)

        from django.utils import timezone

        from events.models import WaitlistOffer

        return WaitlistOffer.objects.filter(
            event=obj,
            status=WaitlistOffer.WaitlistOfferStatus.PENDING,
            expires_at__gt=timezone.now(),
            is_cutoff_batch=False,
        ).count()


class EventInListSchema(EventBaseSchema):
    city: CitySchema | None = None


class EventComplianceSchema(Schema):
    """What the countries reaching this event allow today (EU layer 1, #1057-#1067).

    Unlike the org-level capabilities, this accounts for where the event is held, so the
    tier editor and checkout can hide exactly what the API would refuse. Detail-only:
    list endpoints don't carry it.
    """

    venue_country: str = Field(description="ISO country of a physical event's venue; empty for virtual events.")
    online_payment: PaymentChannelCapability
    offline_payment: PaymentChannelCapability
    attendee_invoicing: AttendeeInvoicingCapability
    notices: list[ComplianceNoticeSchema]


class GeneratedEventSchema(EventBaseSchema):
    """An event in full, without the checkbox texts: for a response that lists many events."""

    city: CitySchema | None = None
    address: str | None = None
    location_maps_url: str | None = None
    location_maps_embed: str | None = None
    check_in_starts_at: AwareDatetime | None = None
    check_in_lead_minutes: int
    check_in_ends_at: AwareDatetime | None = None
    schedule: list[EventScheduleSessionSchema] = []
    faq: list[FaqEntrySchema] = []
    vat_country_code: str = ""
    effective_vat_country: str = ""
    vat_country_mismatch: bool = Field(
        default=False,
        description="Organizer warning (#869): the event's VAT country differs from the organization's — "
        "a local VAT registration or OSS may be needed; ask a tax adviser.",
    )

    compliance: EventComplianceSchema
    attendee_names_shared: bool = Field(
        default=False,
        description="True when the organization can receive attendee names in webhook messages (#1683): "
        "the frontend then shows the attendee notice.",
    )

    @staticmethod
    def resolve_attendee_names_shared(obj: Event, context: t.Any) -> bool:
        """Does an enabled destination of the organization carry attendee names?

        One query per organization and request: a list of events of one organization asks once.
        """
        request = context["request"]
        cache: dict[t.Any, bool] = request.__dict__.setdefault("_attendee_names_shared", {})
        if obj.organization_id not in cache:
            cache[obj.organization_id] = organization_shares_attendee_names(obj.organization_id)
        return cache[obj.organization_id]

    @staticmethod
    def resolve_compliance(obj: Event) -> EventComplianceSchema:
        """The event's effective compliance capabilities (same decisions the gates enforce)."""
        result = event_compliance(obj)
        return EventComplianceSchema(
            venue_country=result.venue_country,
            online_payment=result.online_payment,
            offline_payment=result.offline_payment,
            attendee_invoicing=result.attendee_invoicing,
            notices=compliance_notices(result.notices),
        )

    @staticmethod
    def resolve_vat_country_mismatch(obj: Event) -> bool:
        """Flag physical events whose VAT country differs from the org's.

        Virtual events are supplied from the org's establishment, so the flag
        never applies to them; orgs without a configured VAT country are
        skipped (nothing to mismatch against).
        """
        org_country = obj.organization.vat_country_code
        if obj.is_virtual or not org_country:
            return False
        return obj.effective_vat_country != org_country.upper()

    @staticmethod
    def resolve_address(obj: Event, context: t.Any) -> str | None:
        """Conditionally return address based on address_visibility setting.

        If the user cannot see the address, returns an explanatory message
        about who can see it based on the address_visibility setting.
        """
        user = context["request"].user
        if obj.can_user_see_address(user):
            return obj.address

        # Return explanation based on visibility setting
        visibility_messages: dict[str, str] = {
            ResourceVisibility.PRIVATE: _("Address visible to invited guests only"),
            ResourceVisibility.MEMBERS_ONLY: _("Address visible to organization members only"),
            ResourceVisibility.STAFF_ONLY: _("Address visible to staff only"),
            ResourceVisibility.ATTENDEES_ONLY: _("Address visible to attendees only"),
        }
        return visibility_messages.get(obj.visibility_flags.address_visibility)

    @staticmethod
    def resolve_location_maps_url(obj: Event, context: t.Any) -> str | None:
        """Return maps URL only if user can see the address."""
        user = context["request"].user
        if obj.can_user_see_address(user):
            return obj.location_maps_url
        return None

    @staticmethod
    def resolve_location_maps_embed(obj: Event, context: t.Any) -> str | None:
        """Return maps embed URL only if user can see the address."""
        user = context["request"].user
        if obj.can_user_see_address(user):
            return obj.location_maps_embed
        return None


class EventDetailSchema(GeneratedEventSchema):
    """The detail of one event."""

    checkboxes: list[CheckboxSchema] = []


class MinimalEventSchema(LogoCoverArtThumbnailMixin):
    id: UUID
    slug: str
    name: str
    start: AwareDatetime
    end: AwareDatetime
    is_open_ended: bool = False
    timezone: str
    logo: str | None = None
    cover_art: str | None = None
    venue: VenueSchema | None = None

    @staticmethod
    def resolve_timezone(obj: t.Any) -> str:
        """Expose the event's IANA timezone (see ``EventSchema.resolve_timezone``).

        Resolvers run on every validation pass, including re-validation of an
        already-serialized ``MinimalEventSchema`` embedded in an explicitly
        constructed response schema (e.g. ``EventUserStatusResponse``), so keep
        the already-resolved value when ``obj`` is not an ``Event``.
        """
        from events.utils import get_event_timezone

        if isinstance(obj, Event):
            return str(get_event_timezone(obj))
        value = obj.get("timezone") if isinstance(obj, dict) else getattr(obj, "timezone", None)
        return str(value) if value else "UTC"


class TagUpdateSchema(BaseModel):
    tags: list[OneToSixtyFourString] = Field(..., description="A list of tag names to add or remove.")


class AttendeeSchema(ProfilePictureSchemaMixin, ModelSchema):
    display_name: str
    bio: str
    role: Organization.OrganizationRole | None

    class Meta:
        model = RevelUser
        fields = ["preferred_name", "pronouns", "first_name", "last_name"]

    @staticmethod
    def resolve_display_name(obj: RevelUser) -> str:
        """The person's name. A person with no name shows as "Attendee", not as the username (an email address)."""
        if obj.erased_at or obj.preferred_name or obj.get_full_name():
            return obj.get_display_name()
        return str(_("Attendee"))
