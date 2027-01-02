"""Guest (unauthenticated) checkout schemas and email-confirmation JWT payloads."""

import typing as t
from decimal import Decimal
from uuid import UUID

from ninja import Schema
from pydantic import UUID4, AwareDatetime, EmailStr, Field

from accounts.schema import BaseEmailJWTPayloadSchema
from common.schema import StrippedString
from events.exceptions import GuestActionErrorCode
from events.models import TicketAttribution

from .attribution import AttributionPayloadMixin
from .checkbox import CheckboxAnswers
from .checkout import BuyerBillingInfoSchema, CheckoutGroupSchema, TicketNoteField
from .ticket_detail import UserTicketSchema

# ---- Guest User Schemas ----


class GuestUserDataSchema(Schema):
    """Base schema for guest user data (no authentication required)."""

    email: EmailStr
    first_name: StrippedString = Field(default="", max_length=150, description="Guest user's first name (optional)")
    last_name: StrippedString = Field(default="", max_length=150, description="Guest user's last name (optional)")
    pronouns: StrippedString = Field(
        default="",
        max_length=100,
        description="Guest user's pronouns (optional). An existing guest account does not change.",
    )
    turnstile_token: str | None = Field(
        default=None,
        max_length=2048,
        description="Cloudflare Turnstile token (`cf-turnstile-response`); required when bot protection is configured",
    )


class GuestMultiTierCheckoutPayload(GuestUserDataSchema, AttributionPayloadMixin):
    """Cart payload for POST /events/{event_id}/checkout/public (#846)."""

    items: list[CheckoutGroupSchema] = Field(..., min_length=1, max_length=20)
    discount_code: str | None = Field(default=None, max_length=64, description="Optional discount code")
    billing_info: BuyerBillingInfoSchema | None = Field(default=None, description="Optional billing info for invoicing")
    checkboxes: CheckboxAnswers = []  # the boxes of the event
    note: TicketNoteField = Field(
        default="", description="Note to the organizer, for the whole purchase; needs the event's `accept_rsvp_notes`"
    )


class GuestActionResponseSchema(Schema):
    """Response after guest action initiated (RSVP or non-online-payment ticket)."""

    message: str = Field(default="Please check your email to confirm your action")


class GuestActionErrorSchema(Schema):
    """Refusal body for a guest RSVP, checkout or confirmation carrying a stable ``code`` (#905).

    ``detail`` is translated and must never be matched on; ``code`` is the
    machine-readable discriminator the frontend keys on to render a proper CTA
    (``guest_account_exists`` → "Log in", ``guest_cart_too_large`` → "log in or
    split your purchase", ``guest_cart_expired`` → "order again": a retry cannot help).
    """

    detail: str
    code: GuestActionErrorCode


class GuestCheckoutResponseSchema(Schema):
    """Combined response for guest checkout - either email confirmation or Stripe checkout."""

    # For a cart that the guest confirms by email first
    message: str | None = Field(None, description="Set when the guest must first confirm by email")
    # For a cart that is paid online at once (Stripe checkout)
    checkout_url: str | None = Field(None, description="Stripe checkout URL (for online payment)")
    tickets: list[UserTicketSchema] = Field(
        default_factory=list,
        description="Created tickets (only present after guest email confirmation for free/offline payments)",
    )
    reservation_id: UUID | None = Field(
        default=None, description="Reservation handle; POST it to the checkout-session endpoint to get the Stripe URL"
    )
    requires_payment: bool = Field(
        default=False,
        description="True: call the checkout-session endpoint next. False with a `message`: nothing is reserved "
        "until the guest clicks the link in the email.",
    )


class GuestActionConfirmSchema(Schema):
    """Request to confirm a guest action via JWT token."""

    token: str = Field(..., description="JWT token from confirmation email")


# ---- Guest JWT Payload Schemas (for email confirmation tokens) ----


class CheckboxTick(t.NamedTuple):
    """One answered checkbox inside a confirmation token (#2071).

    A tuple, so it serialises as a short list: the token has a length limit. No text: it is in ``CheckboxText``
    under ``id``. A plain ``UUID`` because the id is a SHA-256 fingerprint, not a v4.
    """

    id: UUID
    accepted: bool
    required: bool  # as at the request


class GuestPronouns(t.NamedTuple):
    """The pronouns that a guest typed, and the position of the guest's own ticket in the cart (#2117)."""

    text: str
    tier_id: UUID
    position: int  # in the tickets of that tier


class GuestRSVPJWTPayloadSchema(BaseEmailJWTPayloadSchema):
    """JWT payload for guest RSVP confirmation."""

    type: t.Literal["guest_rsvp"] = "guest_rsvp"
    event_id: UUID4
    answer: t.Literal["yes", "no", "maybe"]
    note: str = Field(default="", max_length=500)
    checkboxes: list[CheckboxTick] = Field(default_factory=list)  # the boxes of the event
    # None: a "no" or "maybe", or a token from before #2071.
    checkbox_answered_at: AwareDatetime | None = None
    # #2118: the invitation link that the click claims. None: there is none, or an earlier release claimed it.
    event_token_id: str | None = Field(default=None, exclude_if=lambda v: v is None)


class GuestTicketItemPayload(Schema):
    """Ticket item info stored in JWT payload for guest checkout confirmation."""

    # Empty string is the "no name given" representation in the token (#845): legacy
    # tokens always carried a non-empty str, so the type stays str and the confirm
    # site maps "" back to TicketPurchaseItem's None.
    guest_name: str = ""
    seat_id: UUID4 | None = None


class GuestCheckoutGroupPayload(Schema):
    """One tier group inside the guest confirmation JWT (#846).

    Mirrors :class:`~events.schema.checkout.CheckoutGroupSchema`, but every field except
    ``tier_id`` is optional-with-defaults: it is decoded from a signed token, not validated
    buyer input, and a group is only ever built server-side from an already-validated cart.
    """

    tier_id: UUID4
    tickets: list[GuestTicketItemPayload] = Field(default_factory=list)
    pwyc_amount: Decimal | None = None
    price_category_id: UUID4 | None = None
    accessible_required: bool = False
    checkboxes: list[CheckboxTick] = Field(default_factory=list)  # the boxes of this tier
    # #2072: the positions in `tickets` that have a person. Their data is never in the token.
    persons: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)


class GuestTicketJWTPayloadSchema(BaseEmailJWTPayloadSchema):
    """JWT payload for guest ticket purchase confirmation.

    Used for every cart that the guest confirms by email before anything is reserved: a cart that is not paid
    online (free, offline, at the door), an online cart that the buyer zeroed (#1430), and an online cart that
    needs a questionnaire on an event with ``accept_guest_questionnaires`` (#2118). Other online carts reserve at
    the request and have no token. The token of the third kind has only ``cart_key``: the cart and the billing
    data wait in ``guest_cart_store``.

    Token-shape version history:
    - **v1** (pre-#846): a single tier's purchase, flattened onto this schema —
      ``tier_id``, ``tickets``, ``pwyc_amount``, ``accessible_required`` and
      ``price_category_id`` at the top level, ``groups`` absent (defaults to ``[]``).
    - **v2** (#846): a multi-tier cart, carried in ``groups`` (one
      :class:`GuestCheckoutGroupPayload` per tier); the legacy flat fields are left at
      their defaults and unused.

    Every legacy flat field is optional-with-defaults so tokens of EITHER generation
    validate — an in-flight v1 token minted just before a deploy must still confirm
    after it. ``confirm_guest_action`` normalizes both shapes into one ``groups`` list
    before doing anything else.
    """

    type: t.Literal["guest_ticket"] = "guest_ticket"
    event_id: UUID4
    # Optional (v2 carries the cart in `groups` instead) — see the class docstring.
    tier_id: UUID4 | None = None
    pwyc_amount: Decimal | None = None
    discount_code: str | None = None
    tickets: list[GuestTicketItemPayload] = Field(default_factory=list)
    # Optional with default so legacy tokens minted before #726 keep validating.
    accessible_required: bool = False
    # Same reason: the best-available zone claim is absent from pre-v3 tokens.
    price_category_id: UUID4 | None = None
    # Hold-owner session captured at checkout; legacy/no-hold tokens carry None
    # and the confirm-time request cookie is used as a fallback.
    guest_session: str | None = None
    # v2 (#846): the cart's groups, one per tier. Empty on every v1 token.
    groups: list[GuestCheckoutGroupPayload] = Field(default_factory=list)
    # #922: already sanitised when the token was minted; absent from earlier tokens.
    attribution: TicketAttribution | None = None
    # #2071: the answers to the boxes of the event, and when the buyer gave them. None: a token from before #2071.
    checkboxes: list[CheckboxTick] = Field(default_factory=list)
    checkbox_answered_at: AwareDatetime | None = None
    # #2072: where the persons wait (`day_member_guest_store`). None: no person, or an earlier token.
    persons_key: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # #2116: once for the purchase. Absent when empty, and from earlier tokens.
    note: str = Field(default="", exclude_if=lambda v: not v)
    # #2117: None when the guest typed none, or no ticket is their own.
    pronouns: GuestPronouns | None = Field(default=None, exclude_if=lambda v: v is None)
    # #2118: the invitation link that the click claims. None: there is none, or an earlier release claimed it.
    event_token_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    # #2118: where the whole cart and the billing data wait (`guest_cart_store`). None: the cart is in this token.
    cart_key: str | None = Field(default=None, exclude_if=lambda v: v is None)


# Discriminated union for guest action payloads
from pydantic import Discriminator, Tag  # noqa: E402

GuestActionPayload = t.Annotated[
    t.Union[
        t.Annotated[GuestRSVPJWTPayloadSchema, Tag("guest_rsvp")],
        t.Annotated[GuestTicketJWTPayloadSchema, Tag("guest_ticket")],
    ],
    Discriminator("type"),
]
