"""Checkout payloads and responses for ticket purchases."""

import typing as t
from decimal import Decimal
from uuid import UUID

from django.utils.translation import gettext_lazy as _
from ninja import Schema
from pydantic import EmailStr, Field, StringConstraints, field_validator, model_validator

# --- Stripe Schemas ---
# StripeOnboardingLinkSchema and StripeAccountStatusSchema live in common.schema
# (shared with accounts/referral). Re-exported here for backwards compatibility.
from common.country import normalize_country_code
from common.schema import NoNul, StrippedString, validate_country_code
from common.schema import StripeAccountStatusSchema as StripeAccountStatusSchema  # noqa: F401, E402
from common.schema import StripeOnboardingLinkSchema as StripeOnboardingLinkSchema  # noqa: F401, E402
from events.models.ticket import TICKET_NOTE_MAX_LENGTH

from .attribution import AttributionPayloadMixin
from .checkbox import CheckboxAnswers
from .day_member import DayMemberInput
from .ticket_detail import UserTicketSchema


class StripeCheckoutSessionSchema(Schema):
    checkout_url: str


class PWYCCheckoutPayloadSchema(Schema):
    """Schema for Pay What You Can checkout payload."""

    pwyc: Decimal = Field(..., ge=1, description="Pay what you can amount, minimum 1")


# ---- Batch Checkout Schemas ----


class TicketPurchaseItem(Schema):
    """Single ticket item in a batch purchase."""

    guest_name: StrippedString | None = Field(
        default=None, max_length=255, description="Name of the ticket holder (optional unless the event requires it)"
    )
    seat_id: UUID | None = Field(default=None, description="Seat ID for USER_CHOICE seat assignment mode")
    day_member: DayMemberInput | None = Field(
        default=None, description="The other person who will use this ticket; null = the buyer's own ticket"
    )

    @field_validator("guest_name", mode="after")
    @classmethod
    def _empty_name_to_none(cls, v: str | None) -> str | None:
        """One 'absent' representation downstream: whitespace-only input becomes None."""
        return v or None

    @model_validator(mode="after")
    def _person_has_no_guest_name(self) -> t.Self:
        """A ticket for another person has no holder name: their name is stored with the person only (#2072)."""
        if self.day_member is not None and self.guest_name is not None:
            raise ValueError(str(_("Do not send a holder name for a ticket with another person.")))
        return self


class BuyerBillingInfoSchema(Schema):
    """Buyer billing info for attendee invoicing at checkout."""

    billing_name: str = Field(..., min_length=1, max_length=255)
    vat_id: str = Field("", max_length=20)
    vat_country_code: str = Field("", max_length=2)
    billing_address: str = ""
    billing_email: str = ""
    billing_address_line1: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    billing_address_line2: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    billing_postal_code: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] = ""
    billing_city: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    billing_subdivision: t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    billing_country_code: t.Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=2)] = ""
    save_to_profile: bool = False

    @field_validator("vat_country_code")
    @classmethod
    def validate_vat_country_code(cls, v: str) -> str:
        """Validate ISO 3166-1 alpha-2 country code or allow empty (``EL`` stays: it is the VAT prefix)."""
        return validate_country_code(v) or ""

    @field_validator("billing_country_code")
    @classmethod
    def validate_billing_country_code(cls, v: str) -> str:
        """Validate the billing country and map the VAT-only ``EL`` to ISO ``GR`` (EN 16931)."""
        return validate_country_code(normalize_country_code(v)) or ""

    @field_validator("billing_email")
    @classmethod
    def validate_billing_email(cls, v: str) -> str:
        """Allow empty string but reject invalid emails."""
        if v:
            from pydantic import TypeAdapter

            TypeAdapter(EmailStr).validate_python(v)
        return v


# ---- Multi-Tier Cart Checkout Schemas (#846) ----


MAX_TICKETS_PER_GROUP = 50


class CheckoutGroupSchema(Schema):
    """One tier's slice of a multi-tier checkout cart."""

    tier_id: UUID
    tickets: list[TicketPurchaseItem] = Field(..., min_length=1, max_length=MAX_TICKETS_PER_GROUP)
    pwyc_amount: Decimal | None = Field(default=None, ge=0, description="Required iff the tier is pay-what-you-can")
    price_category_id: UUID | None = Field(default=None, description="Zone the best-available picker draws from")
    accessible_required: bool = Field(
        default=False, description="Accessible pool for this group's BEST_AVAILABLE block"
    )
    checkboxes: CheckboxAnswers = []  # the boxes of this tier


TicketNoteField = t.Annotated[str, StringConstraints(strip_whitespace=True, max_length=TICKET_NOTE_MAX_LENGTH), NoNul]


class MultiTierCheckoutPayload(AttributionPayloadMixin):
    """Cart payload for POST /events/{event_id}/checkout."""

    items: list[CheckoutGroupSchema] = Field(..., min_length=1, max_length=20)
    discount_code: str | None = Field(default=None, max_length=64)
    billing_info: BuyerBillingInfoSchema | None = Field(default=None)
    checkboxes: CheckboxAnswers = []  # the boxes of the event
    note: TicketNoteField = Field(
        default="", description="Note to the organizer, for the whole purchase; needs the event's `accept_rsvp_notes`"
    )


class BatchCheckoutResponse(Schema):
    """Response for batch checkout operations."""

    checkout_url: str | None = Field(None, description="Stripe checkout URL (for online payment)")
    tickets: list[UserTicketSchema] = Field(
        default_factory=list, description="Created tickets (for free/offline payments)"
    )
    reservation_id: UUID | None = Field(
        default=None, description="Reservation handle; POST it to the checkout-session endpoint to get the Stripe URL"
    )
    requires_payment: bool = Field(
        default=False,
        description="True for online tiers: call the checkout-session endpoint next. False = already complete.",
    )


class CheckoutSessionResponse(Schema):
    """Response of the checkout-session endpoint: the Stripe URL to redirect to."""

    checkout_url: str = Field(..., description="Stripe checkout URL")
