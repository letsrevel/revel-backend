"""Ticket tier schemas: pricing, seating configuration, and admin CRUD."""

import typing as t
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from django.db.models import Q
from ninja import ModelSchema, Schema
from pydantic import UUID4, AwareDatetime, Field, model_validator

from common.schema import (
    OffsetBoundedDatetime,
    OneToOneFiftyString,
    StrippedString,
    VatExemptionReason,
    viewer_from_context,
)
from events import models
from events.compliance.enforcement import attendee_invoicing_active
from events.models import TicketTier
from events.models.ticket import MAX_CHECK_IN_OFFSET
from events.utils.day_member_notice import current_confirmation
from events.utils.refund_policy import (
    MAX_CANCELLATION_DEADLINE_MINUTES,
    RefundPolicy,
    RefundPolicyInput,
    RefundPolicyTier,
    effective_cancellation_deadline_minutes,
)
from events.utils.tier_pricing import painted_categories, parse_price_map, unsellable_zone_ids

from .checkbox import CheckboxesEditSchema, CheckboxSchema
from .day_member import DayMemberNoticeConfirmationSchema, DayMemberNoticeInput
from .organization import MembershipTierSchema
from .venue import TierPricingGapSchema, TierUnsellableZoneSchema, VenueSchema, VenueSectorSchema

# RefundPolicy + RefundPolicyTier (with the monotonic-tiers validator) live in
# events.utils.refund_policy so services, models, and schemas share one source
# of truth. Re-export under the "Schema" suffix for API documentation clarity.
RefundPolicyTierSchema = RefundPolicyTier
RefundPolicySchema = RefundPolicy

# Supported currencies — must match frankfurter.dev for exchange rate availability
Currencies = t.Literal[
    "EUR",  # Euro
    "USD",  # US Dollar
    "GBP",  # British Pound Sterling
    "JPY",  # Japanese Yen
    "AUD",  # Australian Dollar
    "CAD",  # Canadian Dollar
    "CHF",  # Swiss Franc
    "CNY",  # Chinese Yuan Renminbi
    "HKD",  # Hong Kong Dollar
    "NZD",  # New Zealand Dollar
    "SEK",  # Swedish Krona
    "KRW",  # South Korean Won
    "SGD",  # Singapore Dollar
    "NOK",  # Norwegian Krone
    "MXN",  # Mexican Peso
    "INR",  # Indian Rupee
    "ZAR",  # South African Rand
    "TRY",  # Turkish Lira
    "BRL",  # Brazilian Real
    "DKK",  # Danish Krone
    "PLN",  # Polish Zloty
    "THB",  # Thai Baht
    "IDR",  # Indonesian Rupiah
    "HUF",  # Hungarian Forint
    "CZK",  # Czech Koruna
    "ILS",  # Israeli Shekel
    "MYR",  # Malaysian Ringgit
    "PHP",  # Philippine Peso
    "RON",  # Romanian Leu
    "ISK",  # Icelandic Krona
]


#: How a ``timedelta`` input is written. The schema advertises a duration string, so the hint names that format.
_DURATION_HINT = "ISO 8601 duration string (PT2H = 2 hours, -PT30M = 30 minutes before, P1D = 1 day)."


class TierCategoryPriceSchema(Schema):
    """The effective price of one price category on one tier.

    Attributes:
        price: What a seat in this category costs, or ``None`` when the tier does not
            price the category — there is no honest number to show, and checkout will
            refuse the seat.
        available: False when the category is painted in the tier's sector but absent
            from the tier's price map. Seats in it must be rendered unselectable: the
            organizer has a configuration gap to fix, and buying is impossible until
            they do.
    """

    id: UUID
    name: str
    color: str
    price: Decimal | None = None
    available: bool = True


class TierSeatPricingSchema(Schema):
    """Server-resolved seat prices for a category-priced tier (spec §7).

    Deliberately *not* the raw ``category_prices`` map: handing the frontend raw rows
    would force it to reimplement the fallback chain, and any drift means the price a
    buyer is shown is not the price they are charged.

    Attributes:
        categories: What this list covers depends on the seating mode.

            - ``user_choice``: every category painted on an active seat of the tier's
              sector, plus any extra category the tier prices. A category painted *after*
              the tier was saved carries ``available=False`` and no price — checkout
              refuses those seats (spec §4.3), so quoting them a price would sell the
              buyer a 400. They are listed rather than omitted so the frontend can grey
              the seats out; silently dropping them would leave those seats unexplained
              and, worse, indistinguishable from unpainted ones.
            - ``best_available``: exactly the categories the tier prices — its sellable
              zones — all of them ``available=True``. The buyer picks a zone, not a seat,
              and a painted category the map omits is not part of this tier, so listing
              it would offer a zone that cannot be bought.
        unpainted: What a seat with no category costs, or ``None`` when no such seat can
            be bought through this tier. It is ``None`` for every ``best_available`` tier
            reaching this schema: the map is non-empty (a flat tier resolves to ``None``
            wholesale), so a zone is mandatory and the candidate pool is filtered to that
            zone's category — an unpainted seat is never a candidate. Rendering
            "Other seats: €45" from a number that can never be charged would quote an
            unbuyable price.
    """

    categories: list[TierCategoryPriceSchema] = Field(default_factory=list)
    unpainted: Decimal | None = None


class TicketTierSchema(ModelSchema):
    id: UUID
    event_id: UUID
    price: Decimal
    currency: str
    total_available: int | None
    groups_available: int | None
    restricted_to_membership_tiers: list[MembershipTierSchema] | None = None
    excluded_membership_tiers: list[MembershipTierSchema] | None = None
    seat_assignment_mode: TicketTier.SeatAssignmentMode
    max_tickets_per_user: int | None = None
    venue: VenueSchema | None = None
    sector: VenueSectorSchema | None = None
    can_purchase: bool = True
    capacity_waived: bool = Field(
        default=False,
        description=(
            "The tier or the event is sold out, but this viewer's invitation, invitation link or waitlist offer "
            "still allows one ticket of this tier."
        ),
    )
    invoicing_available: bool = False
    refund_policy: RefundPolicySchema | None = None
    seat_pricing: TierSeatPricingSchema | None = None
    effective_check_in_opens_at: AwareDatetime | None = None
    effective_check_in_closes_at: AwareDatetime | None = None
    cancellation_deadline_minutes: int | None = None
    cancellation_deadline_hours: int | None = Field(
        default=None, description="Deprecated: use cancellation_deadline_minutes. Whole hours, rounded down."
    )

    class Meta:
        model = TicketTier
        fields = [
            "id",
            "name",
            "description",
            "price",
            "price_type",
            "pwyc_min",
            "pwyc_max",
            "currency",
            "sales_start_at",
            "sales_end_at",
            "sales_paused",
            "check_in_opens_offset",
            "check_in_closes_offset",
            "purchasable_by",
            "payment_method",
            "manual_payment_instructions",
            "seat_assignment_mode",
            "max_tickets_per_user",
            "people_per_ticket",
            "require_guest_names",
            "display_order",
            "allow_user_cancellation",
            "cancellation_deadline_hours",
        ]

    @staticmethod
    def resolve_can_purchase(obj: TicketTier) -> bool:
        """Resolve from annotated attribute, defaults to True if not set."""
        return getattr(obj, "_can_purchase", True)

    @staticmethod
    def resolve_capacity_waived(obj: TicketTier) -> bool:
        """Resolve from the attribute the public listing sets, False elsewhere."""
        return getattr(obj, "_capacity_waived", False)

    @staticmethod
    def resolve_total_available(obj: t.Any, context: t.Any) -> int | None:
        """Remaining stock for this tier, gated by the event's ``show_capacity``.

        ``None`` already means "unlimited stock" on this field, and it now also
        means "not disclosed" when the event hides capacity from a non-privileged
        viewer. Clients that need to tell the two apart read
        ``event.visibility_settings.show_capacity``.

        ``obj`` is not always a ``TicketTier``: ninja re-validates whatever a route
        returns against its declared response schema, so a service that already
        built a ``UserTicketSchema`` (``BatchCheckoutResponse`` in
        ``events.service.guest``) hands this resolver an assembled
        ``TicketTierSchema`` on the second pass. That instance carries no
        ``event``, and its ``total_available`` was already gated on the first
        pass, so it is passed through untouched.

        When the listing attached the event's remaining capacity, the figure is
        clamped to it, since checkout enforces both the tier and event limits.
        """
        event = getattr(obj, "event", None)
        if event is None:
            return t.cast(int | None, getattr(obj, "total_available", None))
        if not event.can_user_see_capacity(viewer_from_context(context)):
            return None
        remaining = getattr(event, "_remaining_capacity", None)
        available = _not_negative(obj.total_available)
        if remaining is None:
            return available
        # ponytail: only ``list_tiers`` attaches ``_remaining_capacity``, so a nested TicketTierSchema
        # (ticket details, invitations) keeps the raw tier figure to avoid a per-event query; upgrade
        # path is annotating those querysets. Checkout also excludes the buyer's own pending waitlist
        # offer, which the listing does not, so a waitlisted buyer may see one fewer spot.
        return _clamp_to_event(available, remaining)

    @staticmethod
    def resolve_groups_available(obj: t.Any, context: t.Any) -> int | None:
        """Whole groups still on sale: ``total_available // people_per_ticket`` (None when unlimited or hidden)."""
        if isinstance(obj, TicketTierSchema):
            return obj.groups_available
        available = TicketTierSchema.resolve_total_available(obj, context)
        return None if available is None else max(available, 0) // obj.people_per_ticket

    @staticmethod
    def resolve_effective_check_in_opens_at(obj: t.Any) -> datetime | None:
        """When check-in opens for this tier, with the tier → event → lead time fallback applied.

        Like ``resolve_total_available``, ``obj`` may be an already-assembled schema on
        ninja's re-validation pass; it carries no ``event`` and is passed through.
        """
        if getattr(obj, "event", None) is None:
            return t.cast(datetime | None, getattr(obj, "effective_check_in_opens_at", None))
        return t.cast(TicketTier, obj).effective_check_in_window()[0]

    @staticmethod
    def resolve_cancellation_deadline_minutes(obj: t.Any) -> int | None:
        """The effective deadline: the minutes column, else the legacy hours column times 60.

        ``obj`` may be an already-assembled schema on ninja's re-validation pass; its value is kept.
        """
        if isinstance(obj, TicketTierSchema):
            return obj.cancellation_deadline_minutes
        return effective_cancellation_deadline_minutes(
            obj.cancellation_deadline_minutes, obj.cancellation_deadline_hours
        )

    @staticmethod
    def resolve_effective_check_in_closes_at(obj: t.Any) -> datetime | None:
        """When check-in closes for this tier, with the tier → event → end fallback applied."""
        if getattr(obj, "event", None) is None:
            return t.cast(datetime | None, getattr(obj, "effective_check_in_closes_at", None))
        return t.cast(TicketTier, obj).effective_check_in_window()[1]

    @staticmethod
    def resolve_invoicing_available(obj: "TicketTier | TicketTierSchema") -> bool:
        """True when the org has attendee invoicing enabled and this tier uses online payment.

        False where a country reaching the event (the org's establishment or the event's
        venue) blocks Revel-issued invoices (EU layer 1, #1107), even if a mode was enabled
        before the gate. An already-built schema (ninja's re-validation pass) keeps its value.
        """
        if isinstance(obj, TicketTierSchema):
            return obj.invoicing_available
        return obj.payment_method == TicketTier.PaymentMethod.ONLINE and attendee_invoicing_active(obj.event)

    @staticmethod
    def resolve_seat_pricing(obj: TicketTier) -> TierSeatPricingSchema | None:
        """Resolve the per-category prices a buyer will actually be charged.

        ``None`` for a flat tier — that is the signal the frontend uses to decide whether
        to render a price legend at all, and it keeps the hot tier-list path at zero extra
        queries for the (overwhelmingly common) flat case. A category-priced tier costs
        exactly one query, and an event has a handful of tiers at most.

        Both seated modes are served. For ``user_choice`` the legend covers every
        category *painted* in the sector as well as every priced one, so a painted-but-
        unpriced category shows up as unavailable — the buyer can click that seat and
        must be told it cannot be sold. For ``best_available`` the buyer never picks a
        seat, only a zone, and the map keys *are* the zones: unpriced painted categories
        are not part of this tier and are omitted rather than shown as unavailable — and
        for the same reason ``unpainted`` is ``None``, since the zone-filtered pool can
        never yield an unpainted seat.
        """
        price_map = parse_price_map(obj.category_prices)
        # A priced map without a venue cannot exist — tier validation rejects categories
        # that don't belong to the tier's venue — so the venue guard is only for mypy.
        if not price_map or obj.venue_id is None:
            return None
        in_scope = Q(id__in=list(price_map))
        if obj.seat_assignment_mode == TicketTier.SeatAssignmentMode.USER_CHOICE:
            in_scope |= Q(seats__sector_id=obj.sector_id, seats__is_active=True)
        categories = (
            models.PriceCategory.objects.filter(in_scope, venue_id=obj.venue_id)
            .distinct()
            .order_by("display_order", "name")
        )
        return TierSeatPricingSchema(
            categories=[
                TierCategoryPriceSchema(
                    id=category.id,
                    name=category.name,
                    color=category.color,
                    # Everything in this queryset is either priced or painted, so "absent from
                    # the map" is exactly "painted but unpriced" — the case checkout refuses.
                    price=price_map.get(category.id),
                    available=category.id in price_map,
                )
                for category in categories
            ],
            unpainted=None if obj.seat_assignment_mode == TicketTier.SeatAssignmentMode.BEST_AVAILABLE else obj.price,
        )


class EventTicketTierSchema(TicketTierSchema):
    """A tier in the tier list of ONE event. Nested and cross-event tiers never carry the checkbox texts."""

    checkboxes: list[CheckboxSchema] = []
    day_members_allowed: bool = False  # the buyer may enter other people (#2072)


# ---- TicketTier Schemas for Admin CRUD ----

# The per-seat-category price map (``{price_category_id: decimal-string}``).
#
# Deliberately typed as an opaque JSON object rather than ``dict[UUID4, Decimal]``:
# pydantic would coerce a JSON float such as ``50.0`` into a Decimal and silently
# persist binary-float money. The map is passed through untouched and validated in
# exactly one place — ``events.utils.tier_pricing.parse_price_map``, reached from
# ``TicketTier.clean()`` — which rejects floats and bools outright. Malformed input
# therefore surfaces as a Django ``ValidationError`` mapped to HTTP 400, never a 500
# and never a silent coercion.
CategoryPriceMap = dict[str, t.Any]


class TicketTierPriceValidationMixin(Schema):
    payment_method: TicketTier.PaymentMethod = TicketTier.PaymentMethod.OFFLINE
    price: Decimal = Field(default=Decimal("0"), ge=0)

    @model_validator(mode="after")
    def validate_minimum_price(self) -> t.Self:
        """Validate the minimum price for ONLINE payments."""
        if self.payment_method == TicketTier.PaymentMethod.ONLINE and self.price < Decimal("1"):
            raise ValueError("Minimum price for ONLINE payments should be at least 1.")
        return self


class TicketTierCreateSchema(TicketTierPriceValidationMixin, CheckboxesEditSchema, DayMemberNoticeInput):
    name: OneToOneFiftyString
    description: StrippedString | None = None
    visibility: TicketTier.Visibility = TicketTier.Visibility.PUBLIC
    purchasable_by: TicketTier.PurchasableBy = TicketTier.PurchasableBy.PUBLIC
    restrict_visibility_to_linked_invitations: bool = False
    restrict_purchase_to_linked_invitations: bool = False
    price_type: TicketTier.PriceType = TicketTier.PriceType.FIXED
    pwyc_min: Decimal = Field(default=Decimal("1"), ge=1)
    pwyc_max: Decimal | None = Field(None, ge=1)
    vat_rate: Decimal | None = Field(None, ge=0, le=100, description="VAT rate override. Null = use org default.")
    vat_exemption_reason: VatExemptionReason = ""

    currency: Currencies = Field(default="EUR", max_length=3)
    sales_start_at: OffsetBoundedDatetime | None = None
    sales_end_at: OffsetBoundedDatetime | None = None
    sales_paused: bool = False
    check_in_opens_offset: timedelta | None = Field(
        default=None,
        ge=-MAX_CHECK_IN_OFFSET,
        le=MAX_CHECK_IN_OFFSET,
        description=f"Check-in opens at event start + this (may be negative). {_DURATION_HINT} Null = event window.",
    )
    check_in_closes_offset: timedelta | None = Field(
        default=None,
        ge=-MAX_CHECK_IN_OFFSET,
        le=MAX_CHECK_IN_OFFSET,
        description=f"Check-in closes at event start + this. {_DURATION_HINT} Null = event window.",
    )
    total_quantity: int | None = None
    restricted_to_membership_tiers_ids: list[UUID4] | None = None
    excluded_membership_tiers_ids: list[UUID4] | None = None
    grants_membership_tier_id: UUID4 | None = None
    manual_payment_instructions: StrippedString | None = None

    # Venue/seating configuration
    seat_assignment_mode: TicketTier.SeatAssignmentMode = TicketTier.SeatAssignmentMode.NONE
    max_tickets_per_user: int | None = None
    people_per_ticket: int = Field(default=1, ge=1, le=20)
    require_guest_names: bool = False
    venue_id: UUID | None = None
    sector_id: UUID | None = None
    category_prices: CategoryPriceMap | None = Field(
        default=None,
        description=(
            "Per-seat-category prices for seated tiers: {price_category_id: decimal-string}. "
            "Partial coverage is allowed in both modes and is never rejected: on user-choice a "
            "painted category left unpriced is refused at checkout and reported as a pricing "
            "gap, and on best-available the keys simply define the tier's sellable zones. "
            "Omitted or null leaves the map at its default (empty); an empty object clears it; a "
            "non-empty object replaces it wholesale. Prices must be decimal strings or integers — "
            "JSON floats are rejected, because binary floats cannot represent money."
        ),
    )

    # None (or omitted) means "append at the bottom"; an explicit value pins the position (#514).
    display_order: int | None = None

    allow_user_cancellation: bool = False
    cancellation_deadline_minutes: int | None = Field(
        default=None,
        ge=0,
        le=MAX_CANCELLATION_DEADLINE_MINUTES,
        description="Minutes before the event start when attendees can no longer cancel (1440 = 1 day). "
        "Null means attendees can cancel until the event starts.",
    )
    cancellation_deadline_hours: int | None = Field(
        default=None,
        ge=0,
        le=MAX_CANCELLATION_DEADLINE_MINUTES // 60,
        description="Deprecated: use cancellation_deadline_minutes, which wins if both are sent. "
        "Hours before the event start when attendees can no longer cancel (48 = 2 days).",
    )
    refund_policy: RefundPolicyInput | None = None

    @model_validator(mode="after")
    def validate_pwyc_fields(self) -> t.Self:
        """Validate PWYC fields consistency."""
        if self.price_type == TicketTier.PriceType.PWYC:
            if self.pwyc_max and self.pwyc_max < self.pwyc_min:
                raise ValueError("PWYC maximum must be greater than or equal to minimum.")
        return self

    @model_validator(mode="after")
    def validate_seat_assignment_requires_sector(self) -> t.Self:
        """Validate that each seat assignment mode comes with the field it reads."""
        if self.seat_assignment_mode == TicketTier.SeatAssignmentMode.BEST_AVAILABLE and self.sector_id is None:
            raise ValueError("A sector is required when seat assignment mode is BEST_AVAILABLE.")
        if self.seat_assignment_mode == TicketTier.SeatAssignmentMode.USER_CHOICE and self.sector_id is None:
            raise ValueError("A sector is required when seat assignment mode is USER_CHOICE.")
        return self


class TicketTierUpdateSchema(TicketTierPriceValidationMixin, CheckboxesEditSchema, DayMemberNoticeInput):
    name: OneToOneFiftyString | None = None
    description: StrippedString | None = None
    visibility: TicketTier.Visibility | None = None
    purchasable_by: TicketTier.PurchasableBy | None = None
    restrict_visibility_to_linked_invitations: bool | None = None
    restrict_purchase_to_linked_invitations: bool | None = None
    price_type: TicketTier.PriceType | None = None
    pwyc_min: Decimal | None = Field(None, ge=1)
    pwyc_max: Decimal | None = Field(None, ge=1)
    vat_rate: Decimal | None = Field(None, ge=0, le=100, description="VAT rate override. Null = use org default.")
    vat_exemption_reason: VatExemptionReason = ""
    currency: Currencies | None = None
    sales_start_at: OffsetBoundedDatetime | None = None
    sales_end_at: OffsetBoundedDatetime | None = None
    sales_paused: bool | None = None
    check_in_opens_offset: timedelta | None = Field(
        default=None,
        ge=-MAX_CHECK_IN_OFFSET,
        le=MAX_CHECK_IN_OFFSET,
        description=f"Check-in opens at event start + this (may be negative). {_DURATION_HINT} Null = event window.",
    )
    check_in_closes_offset: timedelta | None = Field(
        default=None,
        ge=-MAX_CHECK_IN_OFFSET,
        le=MAX_CHECK_IN_OFFSET,
        description=f"Check-in closes at event start + this. {_DURATION_HINT} Null = event window.",
    )
    total_quantity: int | None = None
    restricted_to_membership_tiers_ids: list[UUID4] | None = None
    excluded_membership_tiers_ids: list[UUID4] | None = None
    grants_membership_tier_id: UUID4 | None = None  # update: omitted keeps, null clears
    manual_payment_instructions: StrippedString | None = None

    # Venue/seating configuration
    seat_assignment_mode: TicketTier.SeatAssignmentMode | None = None
    max_tickets_per_user: int | None = None
    people_per_ticket: int | None = Field(default=None, ge=1, le=20)  # omitted/null keeps
    require_guest_names: bool | None = None  # omitted/null keeps
    venue_id: UUID | None = None
    sector_id: UUID | None = None
    category_prices: CategoryPriceMap | None = Field(
        default=None,
        description=(
            "Per-seat-category prices for seated tiers: {price_category_id: decimal-string}. "
            "Partial coverage is allowed in both modes and is never rejected: on user-choice a "
            "painted category left unpriced is refused at checkout and reported as a pricing "
            "gap, and on best-available the keys simply define the tier's sellable zones. "
            "Omitted or null leaves the existing map untouched; an empty object clears it; a "
            "non-empty object replaces it wholesale. Prices must be decimal strings or integers — "
            "JSON floats are rejected, because binary floats cannot represent money."
        ),
    )

    display_order: int | None = None

    allow_user_cancellation: bool | None = None
    cancellation_deadline_minutes: int | None = Field(
        default=None,
        ge=0,
        le=MAX_CANCELLATION_DEADLINE_MINUTES,
        description="Minutes before the event start when attendees can no longer cancel (1440 = 1 day). "
        "Null means attendees can cancel until the event starts.",
    )
    cancellation_deadline_hours: int | None = Field(
        default=None,
        ge=0,
        le=MAX_CANCELLATION_DEADLINE_MINUTES // 60,
        description="Deprecated: use cancellation_deadline_minutes, which wins if both are sent. "
        "Hours before the event start when attendees can no longer cancel (48 = 2 days).",
    )
    refund_policy: RefundPolicyInput | None = None

    @model_validator(mode="after")
    def validate_pwyc_fields(self) -> t.Self:
        """Validate PWYC fields consistency."""
        if self.price_type == TicketTier.PriceType.PWYC:
            if self.pwyc_max and self.pwyc_min and self.pwyc_max < self.pwyc_min:
                raise ValueError("PWYC maximum must be greater than or equal to minimum.")
        return self

    @model_validator(mode="after")
    def validate_seat_assignment_requires_sector(self) -> t.Self:
        """Validate that a mode being explicitly set comes with the field it reads."""
        if self.seat_assignment_mode == TicketTier.SeatAssignmentMode.BEST_AVAILABLE and self.sector_id is None:
            raise ValueError("A sector is required when seat assignment mode is BEST_AVAILABLE.")
        if self.seat_assignment_mode == TicketTier.SeatAssignmentMode.USER_CHOICE and self.sector_id is None:
            raise ValueError("A sector is required when seat assignment mode is USER_CHOICE.")
        return self


class ExternalSalesSchema(Schema):
    """Sold count on one external listing platform, for the organizer's combined view (spec §11)."""

    provider: str
    quantity_sold: int
    updated_at: AwareDatetime | None = None
    paused: bool


def _not_negative(total_available: int | None) -> int | None:
    """A tier sold over its quantity (an invitation waiver) has 0 left, not less."""
    return None if total_available is None else max(total_available, 0)


def _clamp_to_event(total_available: int | None, remaining: int | None) -> int | None:
    """Clamp a tier's remaining stock to the event's remaining capacity (``None`` = no limit)."""
    if remaining is None:
        return total_available
    return remaining if total_available is None else min(total_available, remaining)


class TicketTierDetailSchema(ModelSchema):
    event_id: UUID
    cancellation_deadline_minutes: int | None = None
    cancellation_deadline_hours: int | None = Field(
        default=None, description="Deprecated: use cancellation_deadline_minutes. Whole hours, rounded down."
    )
    total_available: int | None = None
    groups_available: int | None = None
    capped_by_event: bool = False
    restricted_to_membership_tiers: list[MembershipTierSchema] | None = None
    excluded_membership_tiers: list[MembershipTierSchema] | None = None
    grants_membership_tier_id: UUID | None = None
    seat_assignment_mode: TicketTier.SeatAssignmentMode
    max_tickets_per_user: int | None = None
    venue: VenueSchema | None = None
    sector: VenueSectorSchema | None = None
    vat_rate: Decimal | None = None
    vat_exemption_reason: str = ""  # declared (not in Meta.fields) so ModelSchema doesn't make it nullable
    invoicing_available: bool = False
    refund_policy: RefundPolicySchema | None = None
    category_prices: CategoryPriceMap = Field(default_factory=dict)
    pricing_gaps: list[TierPricingGapSchema] = Field(default_factory=list)
    unsellable_zones: list[TierUnsellableZoneSchema] = Field(default_factory=list)
    external_sales: list[ExternalSalesSchema] = Field(default_factory=list)
    checkboxes: list[CheckboxSchema] = []
    day_member_notice: DayMemberNoticeConfirmationSchema | None = None

    class Meta:
        model = TicketTier
        fields = [
            "id",
            "name",
            "description",
            "visibility",
            "payment_method",
            "purchasable_by",
            "restrict_visibility_to_linked_invitations",
            "restrict_purchase_to_linked_invitations",
            "price",
            "price_type",
            "pwyc_min",
            "pwyc_max",
            "currency",
            "sales_start_at",
            "sales_end_at",
            "sales_paused",
            "check_in_opens_offset",
            "check_in_closes_offset",
            "created_at",
            "updated_at",
            "total_quantity",
            "quantity_sold",
            "manual_payment_instructions",
            "restricted_to_membership_tiers",
            "excluded_membership_tiers",
            "seat_assignment_mode",
            "max_tickets_per_user",
            "people_per_ticket",
            "require_guest_names",
            "display_order",
            "vat_rate",
            "allow_user_cancellation",
            "cancellation_deadline_hours",
        ]

    @staticmethod
    def resolve_day_member_notice(obj: t.Any) -> t.Any:
        """The newest confirmation of the organizer notice; a list prefetches the rows."""
        if isinstance(obj, TicketTierDetailSchema):
            return obj.day_member_notice
        return current_confirmation(obj)

    @staticmethod
    def resolve_cancellation_deadline_minutes(obj: t.Any) -> int | None:
        """The effective deadline: the minutes column, else the legacy hours column times 60."""
        if isinstance(obj, TicketTierDetailSchema):
            return obj.cancellation_deadline_minutes
        return effective_cancellation_deadline_minutes(
            obj.cancellation_deadline_minutes, obj.cancellation_deadline_hours
        )

    @staticmethod
    def resolve_total_available(obj: t.Any) -> int | None:
        """Remaining stock, clamped to the event's remaining capacity when the listing annotated it.

        Create/update responses carry no annotation and keep the raw tier figure. ``obj`` may be an
        already-assembled schema on ninja's re-validation pass; its resolved value is passed through.
        """
        if isinstance(obj, TicketTierDetailSchema):
            return obj.total_available
        return _not_negative(_clamp_to_event(obj.total_available, getattr(obj, "event_remaining_capacity", None)))

    @staticmethod
    def resolve_groups_available(obj: t.Any) -> int | None:
        """Whole groups still on sale: ``total_available // people_per_ticket`` (None when unlimited)."""
        if isinstance(obj, TicketTierDetailSchema):
            return obj.groups_available
        available = TicketTierDetailSchema.resolve_total_available(obj)
        return None if available is None else max(available, 0) // obj.people_per_ticket

    @staticmethod
    def resolve_capped_by_event(obj: t.Any) -> bool:
        """True when the event-wide cap, not the tier's own stock, is what limits ``total_available``."""
        if isinstance(obj, TicketTierDetailSchema):
            return obj.capped_by_event
        remaining = getattr(obj, "event_remaining_capacity", None)
        return remaining is not None and _clamp_to_event(obj.total_available, remaining) != obj.total_available

    @staticmethod
    def resolve_invoicing_available(obj: "TicketTier | TicketTierDetailSchema") -> bool:
        """True when the org has attendee invoicing enabled and this tier uses online payment.

        False where a country reaching the event (the org's establishment or the event's
        venue) blocks Revel-issued invoices (EU layer 1, #1107), even if a mode was enabled
        before the gate. An already-built schema (ninja's re-validation pass) keeps its value.
        """
        if isinstance(obj, TicketTierDetailSchema):
            return obj.invoicing_available
        return obj.payment_method == TicketTier.PaymentMethod.ONLINE and attendee_invoicing_active(obj.event)

    @staticmethod
    def resolve_pricing_gaps(obj: TicketTier) -> list[TierPricingGapSchema]:
        """Categories painted in the tier's sector that the map does not price.

        A configuration error only the organizer can fix: ``paint_seats`` is venue-scoped
        and deliberately never fails (spec §4.3), so a repaint at the venue level can
        leave an already-saved tier out of step with its sector. Nothing else tells the
        admin, so the tier form warns from this field. Two distinct cases produce a gap:

        - **A mapped user-choice tier missing a painted category.** Checkout refuses those
          seats (spec §4.3). Nothing refuses the *tier*: coverage is advisory, never a
          save-time rule, because paint is venue-wide state the tier's own save does not
          control — enforcing it there only ever blocked unrelated writes (see
          ``tier_pricing.validate_category_prices``).
        - **A tier of either mode with an *empty* map over a painted sector.** Flat pricing
          is a legitimate choice — an organizer may paint purely for colour-coding — so this
          is never rejected at write time. But it also silently sells a premium seat at the
          flat price, which is the exact mispricing this feature exists to prevent, so the
          organizer is shown what they are flattening. Advisory, not an error.

        A **mapped best-available** tier reports nothing: there the map keys define the
        tier's sellable zones, so a painted category the map omits is not a gap — it is
        simply not a zone of this tier, and reporting it would be a permanent false alarm.
        A tier whose sector carries no paint at all likewise reports nothing, in every mode.

        Computed, never stored — a stored flag would desync on the next repaint.

        # ponytail: one query per *seated* tier on the admin tier list (unseated tiers cost
        # nothing). An event has a handful of tiers, so this is well under the noise floor;
        # if that ever changes, prefetch the sectors' painted categories once in
        # ``list_ticket_tiers`` and resolve from that map.
        """
        if obj.seat_assignment_mode == TicketTier.SeatAssignmentMode.NONE:
            return []
        price_map = parse_price_map(obj.category_prices)
        if price_map and obj.seat_assignment_mode != TicketTier.SeatAssignmentMode.USER_CHOICE:
            return []
        gaps = painted_categories(obj.sector_id).exclude(id__in=list(price_map)).order_by("display_order", "name")
        return [TierPricingGapSchema(id=c.id, name=c.name, color=c.color) for c in gaps]

    @staticmethod
    def resolve_unsellable_zones(obj: TicketTier) -> list[TierUnsellableZoneSchema]:
        """Zones this best-available tier prices that no live seat of its sector carries.

        The exact converse of :meth:`resolve_pricing_gaps`, and the *only* signal for it:
        a best-available buyer must name a zone, ``resolve_requested_zone`` accepts any
        map key, and ``load_candidates`` then intersects it with the sector — so a key
        painted nowhere yields an empty pool and every buyer who picks it gets a 409
        "not enough adjacent seats" with nothing anywhere explaining why. Typically a typo
        or a category from the wrong sector; occasionally a repaint that took the last seat
        of a zone away, which the organizer never sees because painting is venue-wide.

        **Not the best-available false alarm.** That one is painted-but-unpriced —
        deliberate scoping, and reported by nothing. This is priced-but-unpainted, which is
        never deliberate: the tier is publishing a zone it cannot fill.

        The condition itself — including the two states where it stays silent (any other
        mode; a sector carrying no paint at all) — is
        :func:`events.utils.tier_pricing.unsellable_zone_ids`, shared verbatim with the
        seat-paint advisory (``SeatPaintResultSchema.unsellable_zone_tiers``) so the tier
        screen and the venue screen can never disagree about what is unsellable. This
        method only supplies the painted set (read from the database) and renders the names.

        Advisory only, like every other coverage signal — paint is venue-wide state a tier
        save does not control, so it can be reported but never enforced.

        # ponytail: one extra query per mapped best-available tier, and only when its sector
        # is painted. Same ceiling and same fix as ``resolve_pricing_gaps`` if tier lists
        # ever grow: prefetch the sectors' painted categories once in the controller.
        """
        if obj.seat_assignment_mode != TicketTier.SeatAssignmentMode.BEST_AVAILABLE:
            return []
        price_map = parse_price_map(obj.category_prices)
        # Skip the read entirely on a flat tier — `unsellable_zone_ids` would answer
        # "nothing" for an empty map whatever the sector carries.
        painted = set(painted_categories(obj.sector_id).values_list("id", flat=True)) if price_map else set()
        unpainted = unsellable_zone_ids(obj.seat_assignment_mode, price_map, painted)
        if not unpainted:
            return []
        zones = models.PriceCategory.objects.filter(id__in=unpainted).order_by("display_order", "name")
        return [TierUnsellableZoneSchema(id=c.id, name=c.name, color=c.color) for c in zones]

    @staticmethod
    def resolve_external_sales(obj: TicketTier) -> list[ExternalSalesSchema]:
        """Per-platform counts via the reverse relation from ``integrations.TierLink`` (no app import needed)."""
        links = getattr(obj, "platform_links", None)
        if links is None:
            return []
        return [
            ExternalSalesSchema(
                provider=tl.event_link.connection.provider,
                quantity_sold=tl.remote_quantity_sold,
                updated_at=tl.counts_updated_at,
                paused=tl.remote_paused,
            )
            for tl in links.all()
        ]


class ReorderSchema(Schema):
    tier_ids: list[UUID]
