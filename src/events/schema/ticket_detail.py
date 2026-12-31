"""Ticket, payment, and check-in schemas."""

import typing as t
from decimal import Decimal
from uuid import UUID

from django.utils.translation import gettext as _
from ninja import ModelSchema, Schema
from pydantic import AwareDatetime, Field

from common.authentication import request_uses_app_token
from common.schema import StrippedString
from common.signing import get_file_url
from events import models
from events.compliance.enforcement import ticket_fields
from events.exceptions import CheckInWindowCode
from events.models import (
    DiscountCode,
    MembershipRecordEndedReason,
    MembershipRecordKind,
    Payment,
    Ticket,
    TicketAttribution,
    TicketSaleSource,
)

from .checkbox import CheckboxAnswerSchema
from .day_member import (
    BuyerDayMemberSchema,
    DayMemberCheckInInput,
    DoorDayMemberSchema,
    TicketDayMemberSummarySchema,
)
from .event import MinimalEventSchema
from .organization import MemberVerificationSchema, MinimalOrganizationMemberSchema
from .staff_view_user import StaffViewUserSchema, resolve_staff_view_user, viewer_sees_phone
from .ticket_tier import Currencies, TicketTierSchema
from .venue import MinimalSeatSchema

if t.TYPE_CHECKING:
    from events.service.member_scan_service import MemberScanResult


class PaymentSchema(ModelSchema):
    """Public representation of a Payment record."""

    status: Payment.PaymentStatus
    currency: Currencies
    stripe_dashboard_url: str

    class Meta:
        model = Payment
        exclude = ["user", "ticket", "raw_response"]


class MinimalPaymentSchema(ModelSchema):
    """Minimal payment info for inclusion in ticket schemas."""

    status: Payment.PaymentStatus

    class Meta:
        model = Payment
        fields = ["id", "status"]


class TicketDiscountCodeSchema(ModelSchema):
    """Minimal discount-code info for inclusion in admin ticket views."""

    discount_type: DiscountCode.DiscountType

    class Meta:
        model = DiscountCode
        fields = ["id", "code", "discount_type", "discount_value", "currency"]


class TicketSeriesPassSchema(Schema):
    """Minimal series-pass info for tickets materialized from a held series pass."""

    held_pass_id: UUID
    series_pass_id: UUID
    name: str


class TicketComplianceLineSchema(Schema):
    """One compliance line printed on the ticket PDF and wallet passes (#1077).

    ``key`` is stable (``organizer``, ``tax_id``, ``ticket_number``, ``issued_at``, ``price``,
    ``notice``, plus country additions such as ``it_reservation``); ``label`` and ``value``
    are translated to the request language.
    """

    key: str
    label: str
    value: str


class GroupMemberSchema(Schema):
    """One person of a group ticket other than the ticket's holder (#1770)."""

    id: UUID
    guest_name: str


def _group_members(obj: t.Any) -> tuple[int | None, list[dict[str, t.Any]]]:
    """Return ``(group_size, group_members)`` for a ticket (see ``Ticket.group_summary``).

    A response that wraps an already-built schema (``BatchCheckoutResponse``, ...) keeps the values that
    schema resolved.
    """
    if isinstance(obj, Schema):
        return obj.group_size, obj.group_members  # type: ignore[attr-defined]
    return t.cast(Ticket, obj).group_summary()


def _resolve_ticket_series_pass(obj: Ticket) -> TicketSeriesPassSchema | None:
    """Resolve the series pass a ticket was materialized from, if any.

    Shared by ``AdminTicketSchema`` and ``UserTicketSchema`` — both expose the same
    ``series_pass`` shape.
    """
    held_pass = obj.held_pass
    if held_pass is None:
        return None
    return TicketSeriesPassSchema(
        held_pass_id=held_pass.id, series_pass_id=held_pass.series_pass_id, name=held_pass.series_pass.name
    )


class TicketMembershipRecordSchema(Schema):
    """The membership record a ticket produced (a day membership, or a standard membership it granted).

    Unlike ``CheckInMembershipSchema`` (the door-staff standing), this identifies the register
    record itself and its end state. REVOKED records are still returned, with
    ``ended_reason="revoked"``, so clients can render or hide them.
    """

    id: UUID
    kind: MembershipRecordKind
    tier_name: str
    valid_until: AwareDatetime | None = None
    ended_reason: MembershipRecordEndedReason | None = None


class AdminTicketSchema(ModelSchema):
    """Schema for pending tickets in admin interface.

    Venue and sector info comes from tier (tier.venue, tier.sector).
    Only seat is included at ticket level for assigned seating.

    Read ``note`` and ``guest_pronouns`` from the ticket list. They are ``null`` for OAuth app tokens, and on
    ``GET .../tickets/{ticket_id}``: the door scanner reads that route, and the door does not show them.
    """

    user: StaffViewUserSchema
    tier: TicketTierSchema
    payment: PaymentSchema | None = None
    guest_name: str
    seat: MinimalSeatSchema | None = None
    membership: MinimalOrganizationMemberSchema | None = None
    price_paid: Decimal | None = None
    discount_code: TicketDiscountCodeSchema | None = None
    discount_amount: Decimal | None = None
    offline_refund_amount: Decimal | None = None
    # How the ticket was issued (#1013) — tells a comp from a sale on the tier's payment method.
    sale_source: TicketSaleSource | None = None
    series_pass: TicketSeriesPassSchema | None = None
    # Organizer-only (#922): deliberately absent from UserTicketSchema.
    attribution: TicketAttribution | None = None
    # True when a country policy made Revel skip this sale's attendee invoice (#1091).
    invoice_skipped: bool = False
    # The membership record THIS ticket produced; ``None`` when it produced none. Tier config is not
    # a proxy for this: grants are not retroactive. Needs ``Ticket.objects.with_membership_record()``.
    membership_record: TicketMembershipRecordSchema | None = None
    # A group ticket is one ticket admitting ``group_size`` people (#1770); ``None`` for a single ticket.
    # ``group_members`` are the other people of the group. Needs ``Ticket.objects.with_group_members()``.
    group_size: int | None = None
    group_members: list[GroupMemberSchema] = Field(default_factory=list)
    # True when the purchase stored a checkbox answer for this ticket (#2071). The answers are on the detail only.
    has_checkbox_answers: bool
    # The other person who will use this ticket (#2072); null for the buyer's own ticket and for OAuth app tokens.
    day_member: TicketDayMemberSummarySchema | None = None
    # The buyer's note, the same on every ticket of the purchase (#2116); "" when there is none.
    note: str | None = None
    # As the guest typed them, on the buyer's own ticket only (#2117). The profile is in ``user``, masked as before.
    guest_pronouns: str | None = None

    class Meta:
        model = Ticket
        fields = [
            "id",
            "status",
            "tier",
            "created_at",
            "guest_name",
            "seat",
            "price_paid",
            "discount_amount",
            "offline_refund_amount",
            "sale_source",
        ]

    @staticmethod
    def resolve_day_member(obj: t.Any, context: t.Any) -> TicketDayMemberSummarySchema | None:
        """From the row that ``Ticket.objects.full()`` joins."""
        if isinstance(obj, Schema):
            return obj.day_member  # type: ignore[attr-defined, no-any-return]
        if request_uses_app_token((context or {}).get("request")):
            return None
        from events.service import day_member_view

        return day_member_view.for_staff_list(obj)

    @staticmethod
    def resolve_note(obj: t.Any, context: t.Any) -> str | None:
        """Null for OAuth app tokens."""
        return None if request_uses_app_token((context or {}).get("request")) else obj.note

    @staticmethod
    def resolve_guest_pronouns(obj: t.Any, context: t.Any) -> str | None:
        """Null for OAuth app tokens."""
        return None if request_uses_app_token((context or {}).get("request")) else obj.guest_pronouns

    @staticmethod
    def resolve_has_checkbox_answers(obj: t.Any) -> bool:
        """From the FK column, so a list needs no join. A wrapped schema keeps its value."""
        if isinstance(obj, Schema):
            return obj.has_checkbox_answers  # type: ignore[attr-defined, no-any-return]
        return obj.checkbox_acceptance_id is not None

    @staticmethod
    def resolve_membership(obj: Ticket) -> models.OrganizationMember | None:
        """Resolve membership from prefetched org_membership_list."""
        memberships = getattr(obj.user, "org_membership_list", None)
        return memberships[0] if memberships else None

    @staticmethod
    def resolve_series_pass(obj: Ticket) -> TicketSeriesPassSchema | None:
        """Resolve the series pass this ticket was issued under."""
        return _resolve_ticket_series_pass(obj)

    @staticmethod
    def resolve_user(obj: Ticket, context: t.Any) -> StaffViewUserSchema:
        """Mask the holder unless they acted toward the organization (``holder_known`` annotation)."""
        return resolve_staff_view_user(
            obj,
            lambda o: o.event.organization_id,
            supplied_name=obj.guest_name,
            include_phone=viewer_sees_phone(context, obj.event.organization_id),
        )

    @staticmethod
    def resolve_membership_record(obj: Ticket) -> dict[str, t.Any] | None:
        """From the ``with_membership_record()`` annotation."""
        return t.cast("dict[str, t.Any] | None", obj.membership_record_data)  # type: ignore[attr-defined]

    @staticmethod
    def resolve_group_size(obj: Ticket) -> int | None:
        """From the list's annotation; one query for an unannotated group."""
        return _group_members(obj)[0]

    @staticmethod
    def resolve_group_members(obj: Ticket) -> list[dict[str, t.Any]]:
        """From the list's annotation; one query for an unannotated group."""
        return _group_members(obj)[1]

    @staticmethod
    def resolve_invoice_skipped(obj: Ticket) -> bool:
        """From the list's annotation; one query for a single ticket."""
        from events.service.skipped_fiscal_document_service import ticket_invoice_skipped

        return ticket_invoice_skipped(obj)


class StaffIssuedTicketSchema(AdminTicketSchema):
    """The staff answer to a box-office sale."""

    # True when the holder is BANNED from the organization or hard-blacklisted in it. For a holder the
    # organization does not know, only a blacklist entry with the email that staff see counts.
    holder_banned: bool


class AdminTicketDetailSchema(AdminTicketSchema):
    """Single-ticket admin view, as the door scanner's confirm dialog reads it.

    Adds the organization's private note about the holder. Same visibility as
    ``CheckInResponseSchema.private_note``: staff with ``check_in_attendees`` and the owner, never
    OAuth app tokens; ``null`` for everyone else. Only ``GET .../tickets/{ticket_id}`` returns it.
    """

    private_note: str | None = None
    # The buyer's checkbox answers (#2071): [] and no time when there are none; both null for OAuth app tokens.
    checkbox_answers: list[CheckboxAnswerSchema] | None = None
    checkbox_answered_at: AwareDatetime | None = None
    # For the door (#2072): attached by the detail route, null for OAuth app tokens.
    day_member: DoorDayMemberSchema | None = None

    @staticmethod
    def resolve_note(obj: t.Any) -> None:  # type: ignore[override]
        """Always null: the door scanner reads this route."""
        return None

    @staticmethod
    def resolve_guest_pronouns(obj: t.Any) -> None:  # type: ignore[override]
        """Always null: the door scanner reads this route."""
        return None

    @staticmethod
    def resolve_day_member(obj: t.Any) -> DoorDayMemberSchema | None:  # type: ignore[override]
        """Only what the route attached: never the raw row."""
        if isinstance(obj, Schema):
            return obj.day_member  # type: ignore[attr-defined, no-any-return]
        return getattr(obj, "door_day_member", None)


class TicketAttributionBucketSchema(Schema):
    """One row of the organizer's attribution breakdown (#922).

    A row with every tag ``None`` is the *direct* bucket: tickets bought without any
    campaign tag in the URL.
    """

    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    utm_content: str | None = None
    count: int


class UserTicketSchema(ModelSchema):
    """Schema for user's own tickets with event details.

    Venue and sector info comes from tier (tier.venue, tier.sector).
    Only seat is included at ticket level for assigned seating.
    """

    event: MinimalEventSchema
    tier: TicketTierSchema
    status: Ticket.TicketStatus
    apple_pass_available: bool
    google_pass_available: bool
    guest_name: str
    payment: MinimalPaymentSchema | None = None
    seat: MinimalSeatSchema | None = None
    price_paid: Decimal | None = None
    discount_amount: Decimal | None = None
    pdf_url: str | None = None
    pkpass_url: str | None = None
    series_pass: TicketSeriesPassSchema | None = None
    # Same lines as the PDF and wallet passes; select what ``Ticket.objects.full()`` does.
    compliance_lines: list[TicketComplianceLineSchema]
    # A group ticket is one ticket admitting ``group_size`` people (#1770); ``None`` for a single ticket.
    group_size: int | None = None
    group_members: list[GroupMemberSchema] = Field(default_factory=list)
    # The other person who will use this ticket (#2072); null for the buyer's own ticket and for OAuth app tokens.
    day_member: BuyerDayMemberSchema | None = None

    class Meta:
        model = Ticket
        fields = [
            "id",
            "status",
            "tier",
            "created_at",
            "checked_in_at",
            "guest_name",
            "seat",
            "price_paid",
            "discount_amount",
        ]

    @staticmethod
    def resolve_day_member(obj: t.Any, context: t.Any) -> BuyerDayMemberSchema | None:
        """What the buyer typed, and the state."""
        if isinstance(obj, Schema):
            return obj.day_member  # type: ignore[attr-defined, no-any-return]
        if request_uses_app_token((context or {}).get("request")):
            return None
        from events.service import day_member_view

        return day_member_view.for_buyer(obj)

    @staticmethod
    def resolve_payment(obj: Ticket) -> Payment | None:
        """Resolve payment for pending tickets."""
        if hasattr(obj, "payment"):
            return obj.payment
        return None

    @staticmethod
    def resolve_pdf_url(obj: Ticket) -> str | None:
        """Resolve cached PDF file to signed URL."""
        return get_file_url(obj.pdf_file)

    @staticmethod
    def resolve_pkpass_url(obj: Ticket) -> str | None:
        """Resolve cached pkpass file to signed URL."""
        return get_file_url(obj.pkpass_file)

    @staticmethod
    def resolve_compliance_lines(obj: "Ticket | UserTicketSchema") -> list[TicketComplianceLineSchema]:
        """Resolve the ticket's compliance lines from the shared PDF/wallet source.

        A response wrapping an already-built ``UserTicketSchema`` (``BatchCheckoutResponse``,
        ``GuestCheckoutResponseSchema``, ...) re-runs resolvers on the schema instance, not
        the ``Ticket``: keep the lines it already resolved.
        """
        if isinstance(obj, UserTicketSchema):
            return obj.compliance_lines
        return [TicketComplianceLineSchema(key=f.key, label=f.label, value=f.value) for f in ticket_fields(obj)]

    @staticmethod
    def resolve_series_pass(obj: Ticket) -> TicketSeriesPassSchema | None:
        """Resolve the series pass this ticket was issued under."""
        return _resolve_ticket_series_pass(obj)

    @staticmethod
    def resolve_group_size(obj: "Ticket | UserTicketSchema") -> int | None:
        """From the list's annotation; one query for an unannotated group."""
        return _group_members(obj)[0]

    @staticmethod
    def resolve_group_members(obj: "Ticket | UserTicketSchema") -> list[dict[str, t.Any]]:
        """From the list's annotation; one query for an unannotated group."""
        return _group_members(obj)[1]


class StaffTicketSchema(UserTicketSchema):
    """The ticket in a staff answer: the person of a ticket as in the staff list, without their email (#2072)."""

    day_member: TicketDayMemberSummarySchema | None = None  # type: ignore[assignment]

    @staticmethod
    def resolve_day_member(obj: t.Any, context: t.Any) -> t.Any:
        """The staff view of the person; null for OAuth app tokens."""
        return AdminTicketSchema.resolve_day_member(obj, context)


class ConfirmedTicketSchema(StaffTicketSchema):
    """The staff answer to a payment confirmation. Never used for the attendee's own views."""

    # True when the holder is BANNED from the organization or hard-blacklisted in it. For a holder the
    # organization does not know, only a blacklist entry with the email that staff see counts.
    holder_banned: bool


class CheckInMembershipSchema(Schema):
    """Membership standing shown to door staff: a standard member, or a day member for this event."""

    kind: MembershipRecordKind
    tier_name: str
    valid_until: AwareDatetime | None = None


class CheckInResponseSchema(ModelSchema):
    """Schema for ticket check-in response."""

    kind: t.Literal["checked_in"] = "checked_in"
    user: StaffViewUserSchema
    tier: TicketTierSchema | None = None
    price_paid: Decimal | None = None
    seat: MinimalSeatSchema | None = None
    sector_name: str | None = None
    # Staff-only (door staff, read-only): set by ``check_in_service.check_in_ticket``.
    private_note: str | None = None
    # Set by ``check_in_service.check_in_ticket`` after the check-in transition.
    membership: CheckInMembershipSchema | None = None
    # True when the holder is BANNED from the organization or hard-blacklisted in it. For a holder the
    # organization does not know, only a blacklist entry with the email that staff see counts.
    holder_banned: bool
    # The whole group is checked in at once (#1770): ``group_size`` people, ``None`` for a single ticket.
    group_size: int | None = None
    group_members: list[GroupMemberSchema] = Field(default_factory=list)
    # Set by ``check_in_service``: the other person who uses this ticket (#2072). Show this name, not the buyer's.
    day_member: DoorDayMemberSchema | None = None

    class Meta:
        model = Ticket
        fields = ["id", "status", "checked_in_at", "tier", "price_paid", "seat"]

    @staticmethod
    def resolve_day_member(obj: t.Any) -> DoorDayMemberSchema | None:
        """Only what the check-in attached: never the raw row."""
        if isinstance(obj, Schema):
            return obj.day_member  # type: ignore[attr-defined, no-any-return]
        return getattr(obj, "door_day_member", None)

    @staticmethod
    def resolve_group_size(obj: Ticket) -> int | None:
        """From the annotation when present; one query for a group."""
        return _group_members(obj)[0]

    @staticmethod
    def resolve_group_members(obj: Ticket) -> list[dict[str, t.Any]]:
        """From the annotation when present; one query for a group."""
        return _group_members(obj)[1]

    @staticmethod
    def resolve_user(obj: Ticket) -> StaffViewUserSchema:
        """Mask the holder unless they acted toward the organization (``holder_known`` annotation)."""
        return resolve_staff_view_user(obj, lambda o: o.event.organization_id, supplied_name=obj.guest_name)

    @staticmethod
    def resolve_sector_name(obj: Ticket) -> str | None:
        """Sector name for door staff redirecting attendees ("Stalls, Row C seat 12")."""
        return obj.sector.name if obj.sector is not None else None


class TicketGuestNameUpdateSchema(Schema):
    """Payload for renaming a ticket holder.

    Required: an omitted field is a 422, so ``PATCH {}`` can never silently clear a
    name. Clearing is an explicit ``""`` (only allowed when the event doesn't
    require names).
    """

    guest_name: StrippedString = Field(..., max_length=255)


class ConfirmPaymentSchema(Schema):
    """Optional payload for confirming offline/at-the-door ticket payment.

    price_paid is required for PWYC tiers and must be omitted for fixed-price tiers.
    """

    price_paid: Decimal | None = Field(None, gt=0)


class CheckInPayloadSchema(ConfirmPaymentSchema, DayMemberCheckInInput):
    """Optional payload for the check-in route.

    ``force`` retries a check-in that was refused for being outside the check-in window.
    It covers the window only: event status, ticket status and payment rules still apply.
    """

    force: bool = False


class CheckInWindowErrorSchema(Schema):
    """400 body when a check-in is outside the check-in window.

    ``tier_name`` is set only when the tier has its own window. ``detail`` is translated and must
    never be matched on; renaming a ``code`` value is a breaking change.
    """

    detail: str
    code: CheckInWindowCode
    opens_at: AwareDatetime
    closes_at: AwareDatetime
    tier_name: str | None = None


class MemberScanTicketSummarySchema(Schema):
    """Minimal ticket row for the multiple-tickets member-scan outcome."""

    id: UUID
    tier_name: str | None = None
    status: Ticket.TicketStatus


class MemberScanResponseSchema(Schema):
    """Member-card scan outcome when no ticket was checked in.

    ``kind`` discriminates against ``CheckInResponseSchema`` in the check-in
    union. ``tickets`` is empty for the no-ticket outcome and lists the
    member's non-cancelled tickets when there are several (staff must scan
    the specific ticket QR — the endpoint never guesses which one to burn).
    """

    kind: t.Literal["member"] = "member"
    member: MemberVerificationSchema
    tickets: list[MemberScanTicketSummarySchema] = Field(default_factory=list)
    detail: str
    membership: CheckInMembershipSchema | None = None

    @classmethod
    def from_result(cls, result: "MemberScanResult") -> "MemberScanResponseSchema":
        """Build the no-check-in scan response (zero or multiple tickets)."""
        if result.tickets:
            detail = str(_("This member holds multiple tickets for this event. Scan the specific ticket QR."))
        else:
            detail = str(_("This member has no ticket for this event."))
        return cls(
            member=MemberVerificationSchema.from_member(result.member, private_note=result.private_note),
            tickets=[
                MemberScanTicketSummarySchema(
                    id=tk.id,
                    tier_name=tk.tier.name if tk.tier else None,
                    status=t.cast(Ticket.TicketStatus, tk.status),
                )
                for tk in result.tickets
            ],
            detail=detail,
            membership=CheckInMembershipSchema.model_validate(result.membership, from_attributes=True)
            if result.membership
            else None,
        )
