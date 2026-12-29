"""Series pass schemas: public listing, quote, checkout, held-pass display, and admin management."""

import typing as t
from decimal import Decimal
from uuid import UUID

from django.utils import timezone
from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, ConfigDict, Field

from accounts.models import RevelUser
from accounts.schema import MemberUserSchema
from common.schema import OffsetBoundedDatetime, OneToOneFiftyString, StrippedString
from events.compliance import PaymentChannelCapability
from events.models import Event, HeldSeriesPass, SeriesPass
from events.models.ticket import TicketTier
from events.schema.attribution import AttributionPayloadMixin
from events.schema.checkbox import CheckboxSchema, PassCheckboxAnswers
from events.schema.checkout import BuyerBillingInfoSchema
from events.schema.staff_view_user import member_view_user
from events.schema.ticket import Currencies
from events.service.event_manager.types import SeriesPassQuestionnaireEventSchema

if t.TYPE_CHECKING:
    from events.service.series_pass_service import TierLinkInput


class SeriesPassSchema(ModelSchema):
    """Public representation of a series pass."""

    payment_method: TicketTier.PaymentMethod
    purchasable_by: TicketTier.PurchasableBy

    class Meta:
        model = SeriesPass
        fields = [
            "id",
            "name",
            "description",
            "price",
            "pro_rata_discount",
            "currency",
            "payment_method",
            "purchasable_by",
            "sales_start_at",
            "sales_end_at",
        ]


class SeriesPassComplianceSchema(Schema):
    """What the countries reaching a pass's upcoming covered events allow today (#1081).

    ``online_payment`` is the decision the compliance gate makes for an ONLINE pass at its
    quoted price: ``blocked`` means ``POST /series-passes/{pass_id}/checkout`` answers 422
    once it reaches that gate (buyer-eligibility or purchasability checks can answer 403 or
    409 first). Offline and free passes don't use the online channel and read ``allowed``.
    """

    online_payment: PaymentChannelCapability


class SeriesPassQuoteSchema(Schema):
    """Current pro-rata price and purchasability for a series pass.

    For an authenticated buyer, `questionnaires_missing` lists the admission questionnaires (the series'
    own and those of the covered events) they can still answer before `POST /series-passes/{pass_id}/checkout`
    can succeed. They may belong to different events, so submit each through its own event: use
    `questionnaire_events`, one entry per missing questionnaire (a `per_event` one appears once per covered
    event), to call `/events/{event_id}/questionnaire/{questionnaire_id}`. `questionnaire_event_id` is the
    event of the first listed questionnaire. A rejected questionnaire whose retake
    is open is listed. Not listed: pending-review ones, failed ones with no retake available yet
    or out of attempts, and past-deadline ones (checkout reports these as a 400 eligibility
    payload). Both are empty/null for anonymous callers, owners, staff, exempt members, when the
    requirement is satisfied, and when the pass is not purchasable (`purchasable` false). They do
    not reflect other checkout blockers, such as already holding the pass.

    `checkboxes` lists the checkboxes of all covered upcoming events and tiers, each text once (empty when
    `purchasable` is false). Send one answer per `id` in `checkboxes` of the checkout.
    """

    price: Decimal
    passed_events: int
    remaining_events: int
    currency: str
    purchasable: bool
    reason: str | None = None
    compliance: SeriesPassComplianceSchema
    questionnaires_missing: list[UUID]
    questionnaire_event_id: UUID | None
    questionnaire_events: list[SeriesPassQuestionnaireEventSchema]
    checkboxes: list[CheckboxSchema]


class SeriesPassSeriesInfoSchema(Schema):
    """Minimal series context nested in a held pass."""

    id: UUID
    name: str
    slug: str


class HeldSeriesPassSchema(ModelSchema):
    """A user's held series pass, with pass/series context and coverage progress.

    Query expectations: callers must ``select_related("series_pass__event_series")``
    and prefetch ``series_pass__tier_links__event`` (e.g. via a ``Prefetch`` selecting
    the tier link's event) — the count resolvers below iterate that prefetched
    relation in Python rather than issuing per-instance queries, so a list of held
    passes serializes without N+1s.
    """

    status: HeldSeriesPass.HeldSeriesPassStatus
    series_pass: SeriesPassSchema
    series: SeriesPassSeriesInfoSchema
    remaining_event_count: int
    total_event_count: int

    class Meta:
        model = HeldSeriesPass
        fields = ["id", "price_paid", "created_at"]

    @staticmethod
    def resolve_series(obj: HeldSeriesPass) -> SeriesPassSeriesInfoSchema:
        """Resolve the minimal series info. Requires ``series_pass__event_series`` select_related."""
        series = obj.series_pass.event_series
        return SeriesPassSeriesInfoSchema(id=series.id, name=series.name, slug=series.slug)

    @staticmethod
    def resolve_total_event_count(obj: HeldSeriesPass) -> int:
        """Count all events covered by the pass. Requires ``series_pass__tier_links`` prefetched."""
        return len(obj.series_pass.tier_links.all())

    @staticmethod
    def resolve_remaining_event_count(obj: HeldSeriesPass) -> int:
        """Count not-yet-started, not-CANCELLED covered events.

        Requires ``series_pass__tier_links__event`` prefetched.
        """
        now = timezone.now()
        return sum(
            1
            for link in obj.series_pass.tier_links.all()
            if link.event.start >= now and link.event.status != Event.EventStatus.CANCELLED
        )


class SeriesPassTierLinkAdminSchema(Schema):
    """Coverage row: the covered event and the tier backing it."""

    event_id: UUID
    event_name: str
    event_start: AwareDatetime
    # Access fields for the admin coverage warnings (#1603).
    event_type: Event.EventType
    event_visibility: Event.Visibility
    event_status: Event.EventStatus
    tier_id: UUID
    tier_name: str
    tier_purchasable_by: TicketTier.PurchasableBy


class SeriesPassAdminSchema(ModelSchema):
    """Organizer-facing series pass: public fields plus management state and coverage.

    Query expectations: annotate ``holder_count`` (active+pending holders) and prefetch
    ``tier_links`` with ``event``/``tier`` selected (see the admin controller's
    ``get_passes_queryset``) — the coverage resolver iterates the prefetched links in
    Python, so a list serializes without N+1s.
    """

    payment_method: TicketTier.PaymentMethod
    purchasable_by: TicketTier.PurchasableBy
    visibility: SeriesPass.Visibility
    holder_count: int
    tier_links: list[SeriesPassTierLinkAdminSchema]

    class Meta:
        model = SeriesPass
        fields = [
            "id",
            "name",
            "description",
            "price",
            "pro_rata_discount",
            "currency",
            "payment_method",
            "purchasable_by",
            "sales_start_at",
            "sales_end_at",
            "visibility",
            "is_active",
            "total_quantity",
        ]

    @staticmethod
    def resolve_tier_links(obj: SeriesPass) -> list[SeriesPassTierLinkAdminSchema]:
        """Serialize prefetched coverage. Requires ``tier_links`` prefetched with event/tier."""
        return [
            SeriesPassTierLinkAdminSchema(
                event_id=link.event_id,
                event_name=link.event.name,
                event_start=link.event.start,
                event_type=Event.EventType(link.event.event_type),
                event_visibility=Event.Visibility(link.event.visibility),
                event_status=Event.EventStatus(link.event.status),
                tier_id=link.tier_id,
                tier_name=link.tier.name,
                tier_purchasable_by=TicketTier.PurchasableBy(link.tier.purchasable_by),
            )
            for link in obj.tier_links.all()
        ]


class SeriesPassCheckoutPayload(AttributionPayloadMixin):
    """Body of ``POST /series-passes/{pass_id}/checkout`` (#922).

    Before #922 the body *was* the billing info object. ``extra="forbid"`` makes a
    client still posting that shape fail with a 422 instead of silently losing its
    billing details.
    """

    model_config = ConfigDict(extra="forbid")

    billing_info: BuyerBillingInfoSchema | None = Field(default=None, description="Optional billing info for invoicing")
    checkboxes: PassCheckboxAnswers = []  # one list for all covered events and tiers


class SeriesPassCheckoutResponseSchema(Schema):
    """Checkout result: a Stripe checkout URL (ONLINE) xor the created held pass (free/offline)."""

    checkout_url: str | None = None
    held_pass: HeldSeriesPassSchema | None = None
    reservation_id: UUID | None = Field(
        default=None, description="Reservation handle; POST it to the checkout-session endpoint to get the Stripe URL"
    )
    requires_payment: bool = Field(
        default=False,
        description="True for ONLINE passes: call the checkout-session endpoint next. False = already complete.",
    )


class SeriesPassTierLinkInputSchema(Schema):
    """One (event, tier) pair to cover with a series pass."""

    event_id: UUID
    tier_id: UUID


class SeriesPassCreateSchema(Schema):
    """Admin payload to create a series pass and its initial coverage."""

    name: OneToOneFiftyString
    description: StrippedString | None = None
    price: Decimal = Field(..., ge=0)
    pro_rata_discount: Decimal = Field(..., ge=0)
    currency: Currencies = Field(default="EUR", max_length=3)
    payment_method: TicketTier.PaymentMethod = TicketTier.PaymentMethod.ONLINE
    purchasable_by: TicketTier.PurchasableBy = TicketTier.PurchasableBy.PUBLIC
    visibility: SeriesPass.Visibility = SeriesPass.Visibility.PUBLIC
    sales_start_at: OffsetBoundedDatetime | None = None
    sales_end_at: OffsetBoundedDatetime | None = None
    total_quantity: int | None = None
    tier_links: list[SeriesPassTierLinkInputSchema] = Field(default_factory=list)

    @property
    def tier_links_as_inputs(self) -> "list[TierLinkInput]":
        """Convert ``tier_links`` to the plain (event_id, tier_id) pairs the service expects."""
        return [{"event_id": link.event_id, "tier_id": link.tier_id} for link in self.tier_links]


class SeriesPassUpdateSchema(Schema):
    """All-optional twin of ``SeriesPassCreateSchema`` for partial updates (``exclude_unset``).

    Coverage (``tier_links``) isn't editable here — use the dedicated tier-links endpoints.
    """

    name: OneToOneFiftyString | None = None
    description: StrippedString | None = None
    price: Decimal | None = Field(None, ge=0)
    pro_rata_discount: Decimal | None = Field(None, ge=0)
    currency: Currencies | None = None
    payment_method: TicketTier.PaymentMethod | None = None
    purchasable_by: TicketTier.PurchasableBy | None = None
    visibility: SeriesPass.Visibility | None = None
    sales_start_at: OffsetBoundedDatetime | None = None
    sales_end_at: OffsetBoundedDatetime | None = None
    total_quantity: int | None = None


class HeldSeriesPassAdminSchema(ModelSchema):
    """Admin-facing view of a held series pass: holder identity, status, and price paid."""

    status: HeldSeriesPass.HeldSeriesPassStatus
    user: MemberUserSchema
    # True when the holder deleted the account (#1476): ``user`` then has no name and a placeholder email,
    # and ``holder_name``/``holder_email`` keep the holder identity. Both are "" for a live account.
    erased: bool

    class Meta:
        model = HeldSeriesPass
        fields = ["id", "price_paid", "created_at", "holder_name", "holder_email"]

    @staticmethod
    def resolve_user(obj: HeldSeriesPass, context: t.Any) -> RevelUser:
        """The holder's account; the phone number needs ``manage_members``."""
        return member_view_user(obj.user, context, obj.series_pass.event_series.organization_id)

    @staticmethod
    def resolve_erased(obj: HeldSeriesPass) -> bool:
        """Whether the holder's account is erased."""
        return obj.user.erased_at is not None


class ConfirmedHeldSeriesPassSchema(HeldSeriesPassAdminSchema):
    """The staff answer to a series-pass payment confirmation."""

    # True when the holder is BANNED from the organization or hard-blacklisted in it. For a holder the
    # organization does not know, only a blacklist entry with the email that staff see counts.
    holder_banned: bool


class HeldSeriesPassCancelSchema(Schema):
    """Optional free-text reason for an admin-initiated held series pass cancellation."""

    reason: str | None = None
