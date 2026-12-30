import typing as t
from uuid import UUID

from django.db.models import Case, Exists, F, IntegerField, OuterRef, Q, QuerySet, Value, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from ninja import Body, Path, Query
from ninja_extra import route
from ninja_extra.pagination import PageNumberPaginationExtra, PaginatedResponseSchema, paginate
from ninja_extra.searching import Searching, searching

from common.api_controller import api_controller
from common.authentication import ScopedJWTAuth
from common.schema import ErrorDetail, ValidationErrorResponse
from common.throttling import ExportThrottle, UserDefaultThrottle, WriteThrottle
from events import filters, models, schema
from events.controllers.permissions import EventPermission, controller_uses_app_token
from events.schema.day_member import DayMemberCheckInErrorSchema, DayMemberErrorSchema
from events.schema.financials import EventFinancialsSchema
from events.service import (
    banned_buyers,
    check_in_service,
    checkbox_staff_view,
    day_member_check_in,
    day_member_view,
    member_scan_service,
    refund_service,
    revenue_aggregation,
    skipped_fiscal_document_service,
    ticket_attribution_service,
    ticket_group,
    ticket_guest_name_service,
    ticket_service,
    ticket_tier_deletion_service,
    waitlist_service,
)
from events.service.batch_ticket_service.eligibility import assert_event_sells_tickets
from events.service.holder_visibility import annotate_holder_known
from oauth.permissions import RequireScope

from .base import EventAdminBaseController

if t.TYPE_CHECKING:
    from common.models import FileExport

TicketOrdering = t.Literal[
    "created_at",
    "-created_at",
    "tier__name",
    "-tier__name",
    "status",
    "-status",
    "tier__payment_method",
    "-tier__payment_method",
    "price",
    "-price",
    "price_paid",
    "-price_paid",
]

# Effective amount actually taken per ticket: the Stripe payment amount (online),
# else the recorded price (offline/at-the-door PWYC, discounted, or category-priced),
# else the tier list price. tier.price is non-nullable (defaults to 0), so the result is
# never NULL — no NULLS FIRST/LAST handling needed. All three operands are already joined
# via Ticket.objects.full(); the COALESCE is annotated so it can be used in ORDER BY.
#
# KNOWN LIMITATION — category-priced tiers (spec §5.5). This is a DB-level expression used
# to sort and display a list; it cannot walk seat → price category → the tier's
# `category_prices` JSON map the way `pricing.recorded_or_resolved_price` does per row, and
# contorting it into a JSON lookup would trade a readable ORDER BY for an unmaintainable one.
# It is therefore wrong in exactly one case: a ticket on a **category-priced tier** whose
# `price_paid` is NULL and which has no `payment` row. Every such ticket falls back to the
# flat `tier.price`, so seats in a category priced *above* the flat price are **under-reported**
# and seats priced *below* it are **over-reported** — and they sort as if they all cost the
# same. That state is only reachable for tickets sold **before** the tier opted into category
# pricing (checkout, box office and unconfirm/confirm all stamp `price_paid` now), so it is a
# bounded legacy tail, not an ongoing drift. The money-bearing paths — refund ceilings
# (`ticket_service._resolve_offline_refund_amount`) and the revenue/VAT report
# (`revenue_sales.sale_of_offline_ticket`) — resolve per row and are unaffected.
EFFECTIVE_PRICE_PAID = Coalesce("payment__amount", "price_paid", "tier__price")

# Check-in codes are a bare canonical ticket UUID (36 chars), a series pass QR payload
# ("series:" + UUID), a membership card QR payload ("member:" + UUID), or the code of the person
# whom a ticket was bought for ("guest:" + UUID, #2072): the longest prefix has 7 chars, so max length
# is 43. See check_in_service.resolve_check_in_ticket_id() and member_scan_service.scan_member_code().
# Bounding length/shape here rejects garbage before it reaches the resolver (422 instead of an unbounded
# str hitting the ORM/service).
CHECK_IN_CODE_PATTERN = (
    r"^(series:|member:|guest:)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


# The detail route takes a ticket UUID or a person's own code, so that staff see the person before the check-in.
TICKET_DETAIL_CODE_PATTERN = CHECK_IN_CODE_PATTERN.replace("series:|member:|", "")


class GroupNameSearching(Searching):
    """``Searching`` whose terms also match the names of a group ticket's companions (#1770).

    The list shows a group as its lead only, so a search for a companion's name must find the lead's row.
    """

    def construct_conditions_for_queryset(self, search_terms: list[str]) -> list[Q]:
        """Add, to each term's conditions, an ``Exists`` on the lead's companions whose name matches."""
        conditions = super().construct_conditions_for_queryset(search_terms)
        companions = models.Ticket.objects.filter(group_id=OuterRef("pk")).exclude(pk=OuterRef("pk"))
        return [
            cond | Q(Exists(companions.filter(guest_name__icontains=term)))
            for cond, term in zip(conditions, search_terms, strict=True)
        ]


# Maps the public ``order_by`` value to the actual queryset ordering field.
TICKET_ORDER_FIELDS: dict[TicketOrdering, str] = {
    "created_at": "created_at",
    "-created_at": "-created_at",
    "tier__name": "tier__name",
    "-tier__name": "-tier__name",
    "status": "status",
    "-status": "-status",
    "tier__payment_method": "tier__payment_method",
    "-tier__payment_method": "-tier__payment_method",
    "price": "tier__price",
    "-price": "-tier__price",
    "price_paid": "effective_price_paid",
    "-price_paid": "-effective_price_paid",
}


@api_controller(
    "/event-admin/{event_id}",
    auth=ScopedJWTAuth(),
    permissions=[RequireScope("org:read"), EventPermission("manage_tickets")],
    tags=["Event Admin"],
    throttle=WriteThrottle(),
)
class EventAdminTicketsController(EventAdminBaseController):
    """Event ticket tier and ticket management endpoints."""

    # ---- Ticket Tiers ----

    @route.get(
        "/ticket-tiers",
        url_name="list_ticket_tiers",
        response=PaginatedResponseSchema[schema.TicketTierDetailSchema],
        permissions=[RequireScope("org:read"), EventPermission("invite_to_event")],
        throttle=UserDefaultThrottle(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    def list_ticket_tiers(self, event_id: UUID) -> QuerySet[models.TicketTier]:
        """List all ticket tiers for an event."""
        event = self.get_one(event_id)
        # Computed once for the event and attached as a constant, so the schema can clamp each
        # tier's ``total_available`` without a per-row query.
        remaining = waitlist_service.event_remaining_capacity(event)
        # No .distinct(): all joins are to-one (#880).
        return (
            models.TicketTier.objects.with_venue_and_sector()
            .with_event_compliance()
            .defer("event__checkboxes")
            .prefetch_related("platform_links__event_link__connection", "day_member_notice_confirmations")
            .filter(event_id=event_id)
            .annotate(event_remaining_capacity=Value(remaining, output_field=IntegerField()))
        )

    @route.post(
        "/ticket-tier",
        url_name="create_ticket_tier",
        # ONLINE tiers are gated on the online-payment prerequisites: 400 when the
        # organization has no Stripe Connect, 422 (``{detail}``, via the static
        # ``BillingInfoRequiredError`` handler) when platform fees apply but its
        # billing info is incomplete. Also 422 ``{detail}`` (``CountryComplianceError``)
        # when the tier would take money through a payment channel blocked where the
        # event is held (e.g. online payment for events in Italy).
        response={
            200: schema.TicketTierDetailSchema,
            400: ValidationErrorResponse | ErrorDetail | DayMemberErrorSchema,
            422: ErrorDetail,
        },
    )
    def create_ticket_tier(self, event_id: UUID, payload: schema.TicketTierCreateSchema) -> models.TicketTier:
        """Create a new ticket tier for an event."""
        event = self.get_one(event_id)
        assert_event_sells_tickets(event)  # 400 for RSVP-only events
        user = None if controller_uses_app_token(self) else self.user()  # an app cannot confirm the notice
        return ticket_service.create_ticket_tier(event, payload, confirming_user=user)

    @route.put(
        "/ticket-tier/{tier_id}",
        url_name="update_ticket_tier",
        # Same gates as create when the update switches the tier to ONLINE payment or resumes
        # sales; 422 ``CountryComplianceError`` when it moves onto (or resumes) a blocked channel.
        response={
            200: schema.TicketTierDetailSchema,
            400: ValidationErrorResponse | ErrorDetail | DayMemberErrorSchema,
            422: ErrorDetail,
        },
    )
    def update_ticket_tier(
        self, event_id: UUID, tier_id: UUID, payload: schema.TicketTierUpdateSchema
    ) -> models.TicketTier:
        """Update a ticket tier."""
        event = self.get_one(event_id)
        tier = get_object_or_404(models.TicketTier, pk=tier_id, event=event)
        user = None if controller_uses_app_token(self) else self.user()  # an app cannot confirm the notice
        return ticket_service.update_ticket_tier(tier, payload, confirming_user=user)

    @route.delete(
        "/ticket-tier/{tier_id}",
        url_name="delete_ticket_tier",
        response={204: None, 409: ErrorDetail},
    )
    def delete_ticket_tier(self, event_id: UUID, tier_id: UUID) -> tuple[int, None]:
        """Delete a ticket tier with no tickets or only unfinished checkouts (409 otherwise: pause or hide it)."""
        event = self.get_one(event_id)
        tier = get_object_or_404(models.TicketTier, pk=tier_id, event=event)
        ticket_tier_deletion_service.delete_ticket_tier(tier)
        return 204, None

    @route.patch(
        "/ticket-tiers/reorder",
        url_name="reorder_ticket_tiers",
        response={204: None},
    )
    def reorder_ticket_tiers(self, event_id: UUID, payload: schema.ReorderSchema) -> tuple[int, None]:
        """Reorder ticket tiers for an event."""
        event = self.get_one(event_id)
        ticket_service.reorder_ticket_tiers(event, payload.tier_ids)
        return 204, None

    # ---- Tickets ----

    @route.get(
        "/tickets",
        url_name="list_tickets",
        response=PaginatedResponseSchema[schema.AdminTicketSchema],
        throttle=UserDefaultThrottle(),
    )
    @paginate(PageNumberPaginationExtra, page_size=20)
    @searching(
        GroupNameSearching,
        search_fields=[
            "user__email",
            "tier__name",
            "guest_name",
            "holder_email",  # an erased holder's kept email (#1476)
            "person_name",  # the other person of a ticket (#2072); both annotated below
            "=person_email",  # the full address only (owner decision)
        ],
    )
    def list_tickets(
        self,
        event_id: UUID,
        params: t.Annotated[filters.AdminTicketFilterSchema, Query(...)],
        source: t.Annotated[t.Literal["pass", "direct"] | None, Query(None)] = None,
        order_by: TicketOrdering = "-created_at",
    ) -> QuerySet[models.Ticket]:
        """List tickets for an event with optional filters.

        Supports filtering by:
        - status: Filter by ticket status (PENDING, ACTIVE, CANCELLED, CHECKED_IN)
        - tier__payment_method: Filter by payment method (ONLINE, OFFLINE, AT_THE_DOOR, FREE)
        - source: Filter by origin ("pass" for series-pass-derived tickets, "direct" for standalone purchases)
        - invoice_skipped: Only sales whose attendee invoice a country policy made Revel skip (#1091)

        Ordering (prefix with '-' for descending):
        - created_at: Purchase date (default: -created_at, newest first)
        - tier__name: Ticket tier, alphabetically
        - status: Ticket status, by stored value
        - tier__payment_method: Payment method, by stored value
        - price: Tier list price
        - price_paid: Effective amount actually paid (online payment, else PWYC amount, else tier price)
        """
        event = self.get_one(event_id)
        # Use full() for AdminTicketSchema (includes user, tier, venue, sector, seat, payment)
        # with_org_membership() prefetches user's membership for "Make Member" feature
        qs = annotate_holder_known(
            models.Ticket.objects.full()
            .without_checkboxes()
            .with_org_membership(event.organization_id)
            .with_membership_record()
            .user_facing()
            .with_group_members()
            .filter(event=event)
            .annotate(invoice_skipped=skipped_fiscal_document_service.invoice_skipped_annotation()),
            event.organization_id,
        )
        # App tokens never see the person of a ticket, so their search must not find one either.
        app_token = controller_uses_app_token(self)
        # A cancelled person is shown to nobody, so a search must not find them either.
        # The answer never holds the email: staff can only search for it.
        waits = Q(day_member__state=models.TicketDayMember.State.WAITING)
        for alias, field in (("person_name", "day_member__full_name"), ("person_email", "day_member__email")):
            found = Value("") if app_token else Case(When(waits, then=F(field)), default=Value(""))
            qs = qs.annotate(**{alias: found})
        if source is not None:
            qs = qs.filter(held_pass__isnull=(source == "direct"))
        qs = params.filter(qs).annotate(effective_price_paid=EFFECTIVE_PRICE_PAID)
        # "-id" is a stable tiebreaker so pagination stays deterministic across equal sort keys.
        # No .distinct(): every filter/search/order field is a to-one join, and DISTINCT over
        # the wide full() select costs ~600ms of Postgres *planning* time per request (#880).
        return qs.order_by(TICKET_ORDER_FIELDS[order_by], "-id")

    # Declared before ``/tickets/{ticket_id}``: ninja matches routes in registration
    # order with a plain string converter, so the literal segment must come first.
    @route.get(
        "/tickets/attribution",
        url_name="ticket_attribution_breakdown",
        response=list[schema.TicketAttributionBucketSchema],
        throttle=UserDefaultThrottle(),
    )
    def ticket_attribution_breakdown(self, event_id: UUID) -> list[ticket_attribution_service.TicketAttributionBucket]:
        """Which campaign tags the event's tickets were bought through (#922).

        One row per distinct `(utm_source, utm_medium, utm_campaign, utm_content)`
        combination with its count of non-cancelled tickets, busiest first. Tickets
        bought without any tag in the URL appear as one row with every tag `null`
        (the *direct* bucket).
        """
        event = self.get_one(event_id)
        return ticket_attribution_service.attribution_breakdown(models.Ticket.objects.user_facing().filter(event=event))

    @route.get(
        "/tickets/{ticket_id}",
        url_name="get_ticket",
        response={200: schema.AdminTicketDetailSchema},
        throttle=UserDefaultThrottle(),
    )
    def get_ticket(
        self,
        event_id: UUID,
        ticket_id: t.Annotated[str, Path(..., min_length=36, max_length=42, pattern=TICKET_DETAIL_CODE_PATTERN)],
    ) -> models.Ticket:
        """Get a ticket by its ID, or by the `guest:<uuid>` code of the person whom it was bought for.

        Carries the private note about the holder for staff who may check attendees in (the door
        scanner's confirm dialog); ``null`` for other staff and for OAuth app tokens. The buyer's
        checkbox answers are ``null`` for OAuth app tokens only.
        """
        event = self.get_one(event_id)
        tickets: QuerySet[models.Ticket] = annotate_holder_known(
            models.Ticket.objects.full().with_membership_record().with_group_members(), event.organization_id
        )
        if not controller_uses_app_token(self) and event.organization.has_org_permission(
            self.user().id, "check_in_attendees", event_id=event.id
        ):
            tickets = check_in_service.annotate_private_note(tickets, event.organization_id)
        ticket = get_object_or_404(
            tickets, pk=check_in_service.resolve_check_in_ticket_id(event, ticket_id), event=event
        )
        # A group is one ticket (#1770): a companion id gets the lead, with the group's size and names.
        if ticket.is_group_companion:
            ticket = get_object_or_404(tickets, pk=ticket.group_id, event=event)
        if day_member_view.person_of(ticket) is not None:
            ticket.private_note = None  # type: ignore[attr-defined]  # about the buyer, not the person at the door
        if not controller_uses_app_token(self):
            checkbox_staff_view.attach_ticket_answers(ticket)
            ticket.door_day_member = day_member_check_in.door_view(  # type: ignore[attr-defined]
                ticket, event.organization
            )
        return ticket

    @route.patch(
        "/tickets/{ticket_id}/guest-name",
        url_name="admin_update_ticket_guest_name",
        response={200: schema.UserTicketSchema},
    )
    def update_ticket_guest_name(
        self, event_id: UUID, ticket_id: UUID, payload: schema.TicketGuestNameUpdateSchema
    ) -> models.Ticket:
        """Rename the holder on an attendee's ticket.

        Clearing the name is only allowed when the event does not require names.
        """
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.full(),
            pk=ticket_id,
            event=event,
        )
        ticket_guest_name_service.update_guest_name(ticket, payload.guest_name)
        return ticket_group.lead_with_members(ticket)  # a member id renames that person; the lead answers

    @route.post(
        "/tickets/{ticket_id}/confirm-payment",
        url_name="confirm_ticket_payment",
        response={200: schema.ConfirmedTicketSchema, 400: ErrorDetail, 409: ErrorDetail},
    )
    def confirm_ticket_payment(
        self,
        event_id: UUID,
        ticket_id: UUID,
        payload: t.Annotated[schema.ConfirmPaymentSchema | None, Body(None)] = None,
    ) -> models.Ticket:
        """Confirm payment for a pending offline ticket and activate it."""
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier"),
            pk=ticket_id,
            event=event,
            status=models.Ticket.TicketStatus.PENDING,
            tier__payment_method__in=[
                models.TicketTier.PaymentMethod.OFFLINE,
                models.TicketTier.PaymentMethod.AT_THE_DOOR,
            ],
        )
        confirmed = ticket_service.confirm_ticket_payment(ticket, price_paid=payload.price_paid if payload else None)
        return banned_buyers.with_holder_banned(confirmed, event.organization)

    @route.post(
        "/tickets/{ticket_id}/unconfirm-payment",
        url_name="unconfirm_ticket_payment",
        response={200: schema.StaffTicketSchema, 400: ErrorDetail, 409: ErrorDetail},
    )
    def unconfirm_ticket_payment(self, event_id: UUID, ticket_id: UUID) -> models.Ticket:
        """Revert a confirmed ticket back to pending status.

        Only applies to OFFLINE payment method. AT_THE_DOOR tickets are always
        ACTIVE (commitment to attend) and should not be reverted to PENDING.
        """
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier"),
            pk=ticket_id,
            event=event,
            status=models.Ticket.TicketStatus.ACTIVE,
            tier__payment_method=models.TicketTier.PaymentMethod.OFFLINE,
        )
        return ticket_service.unconfirm_ticket_payment(ticket)

    @route.post(
        "/tickets/{ticket_id}/mark-refunded",
        url_name="mark_ticket_refunded",
        response={200: schema.UserTicketSchema},
    )
    def mark_ticket_refunded(
        self,
        event_id: UUID,
        ticket_id: UUID,
        payload: t.Annotated[schema.AdminRefundTicketSchema | None, Body(None)] = None,
    ) -> models.Ticket:
        """Mark a manual offline/at-the-door ticket as refunded and cancel it.

        This endpoint is for manually-collected payments only. Online (Stripe) tickets
        are refunded via the Stripe Dashboard and handled automatically by webhooks.
        """
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier", "payment"),
            pk=ticket_id,
            event=event,
            tier__payment_method__in=[
                models.TicketTier.PaymentMethod.OFFLINE,
                models.TicketTier.PaymentMethod.AT_THE_DOOR,
            ],
        )
        return ticket_service.mark_offline_ticket_refunded(
            ticket,
            cancelled_by=self.user(),
            reason=payload.cancellation_reason if payload else None,
            refund_amount=payload.refund_amount if payload else None,
        )

    @route.post(
        "/tickets/{ticket_id}/cancel",
        url_name="cancel_ticket",
        response={
            200: schema.UserTicketSchema,
            400: ErrorDetail,
            409: ErrorDetail,
            402: ErrorDetail,
            502: ErrorDetail,
        },
    )
    def cancel_ticket(
        self,
        event_id: UUID,
        ticket_id: UUID,
        payload: t.Annotated[schema.AdminRefundTicketSchema | None, Body(None)] = None,
    ) -> models.Ticket:
        """Cancel a ticket, of any payment method, and record organizer audit fields.

        An optional ``refund_amount`` issues a Stripe refund alongside the cancellation
        for online tickets, or records a manual refund for offline/at-the-door ones.
        """
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier"),
            pk=ticket_id,
            event=event,
        )
        return refund_service.admin_cancel_ticket(
            ticket,
            cancelled_by=self.user(),
            reason=payload.cancellation_reason if payload else None,
            refund_amount=payload.refund_amount if payload else None,
        )

    @route.post(
        "/tickets/{ticket_id}/refund",
        url_name="refund_ticket_payment",
        response={
            200: schema.TicketRefundSchema,
            400: ErrorDetail,
            409: ErrorDetail,
            402: ErrorDetail,
            502: ErrorDetail,
        },
    )
    def refund_ticket_payment(
        self,
        event_id: UUID,
        ticket_id: UUID,
        payload: t.Annotated[schema.AdminIssueRefundSchema | None, Body(None)] = None,
    ) -> models.Refund:
        """Refund an online ticket payment (full or partial) without cancelling the ticket.

        Returns the ``Refund`` row in PENDING status — the ``charge.refunded`` webhook
        finalizes it to SUCCEEDED once Stripe confirms the transfer.
        """
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier", "event__organization"),
            pk=ticket_id,
            event=event,
        )
        return refund_service.issue_refund_for_ticket(
            ticket,
            amount=payload.amount if payload else None,
            initiated_by=self.user(),
            reason=(payload.reason if payload else None) or "",
            source=models.Refund.Source.ORGANIZER_API,
        )

    @route.get(
        "/tickets/{ticket_id}/refund-context",
        url_name="ticket_refund_context",
        response={200: schema.TicketRefundContextSchema},
        throttle=UserDefaultThrottle(),
    )
    def ticket_refund_context(self, event_id: UUID, ticket_id: UUID) -> schema.TicketRefundContextSchema:
        """Amounts paid/refunded/remaining plus the policy-suggested refund, for FE quick-select."""
        event = self.get_one(event_id)
        ticket = get_object_or_404(
            models.Ticket.objects.select_related("tier", "seat", "payment", "event").prefetch_related(
                "payment__refunds"
            ),
            pk=ticket_id,
            event=event,
        )
        ctx = refund_service.build_refund_context(ticket, timezone.now())
        return schema.TicketRefundContextSchema(
            payment_method=ctx.payment_method,
            amount_paid=ctx.amount_paid,
            currency=ctx.currency,
            total_refunded=ctx.total_refunded,
            total_pending=ctx.total_pending,
            remaining_refundable=ctx.remaining_refundable,
            policy_suggested_amount=ctx.policy_suggested_amount,
            refunds=[schema.TicketRefundSchema.from_orm(r) for r in ctx.refunds],
        )

    @route.post(
        "/tickets/{code}/check-in",
        url_name="check_in_ticket",
        response={
            200: schema.CheckInResponseSchema | schema.MemberScanResponseSchema,
            400: schema.CheckInWindowErrorSchema | ValidationErrorResponse | ErrorDetail,
            409: DayMemberCheckInErrorSchema,
        },
        permissions=[RequireScope("org:read"), EventPermission("check_in_attendees")],
    )
    def check_in_ticket(
        self,
        event_id: UUID,
        code: t.Annotated[str, Path(..., min_length=36, max_length=43, pattern=CHECK_IN_CODE_PATTERN)],
        payload: t.Annotated[schema.CheckInPayloadSchema | None, Body(None)] = None,
    ) -> models.Ticket | schema.MemberScanResponseSchema:
        """Check in a scanned code: ticket UUID, series pass, person of a ticket (`guest:<uuid>`), or membership card.

        Membership cards are report-only unless the member holds exactly one
        non-cancelled ticket for this event, in which case it is checked in.

        Outside the check-in window the answer is a 400 with a ``code`` and the window times.
        Send ``force=true`` to check in anyway; it covers the window only.

        A ticket for another person answers 409 when staff must act first: see ``confirm_person`` and
        ``without_membership``.
        """
        event = self.get_one(event_id)
        price_paid = payload.price_paid if payload else None
        force = payload.force if payload else False
        # String-prefix dispatch: no branch pays queries for another namespace's
        # lookup — the bare-UUID ticket path (the common case) stays query-free
        # until its own fetch inside check_in_ticket.
        # Private notes are session-only: app tokens check in but never read the note.
        include_note = not controller_uses_app_token(self)
        if code.startswith(models.OrganizationMember.QR_PREFIX):
            result = member_scan_service.scan_member_code(
                event, code, self.user(), price_paid=price_paid, include_note=include_note, force=force
            )
            if result.checked_in is not None:
                return result.checked_in
            return schema.MemberScanResponseSchema.from_result(result)
        ticket_id = check_in_service.resolve_check_in_ticket_id(event, code)
        return check_in_service.check_in_ticket(
            event,
            ticket_id,
            self.user(),
            price_paid=price_paid,
            include_note=include_note,
            force=force,
            code=code,
            confirm_person=payload.confirm_person if payload else False,
            without_membership=payload.without_membership if payload else False,
            show_person=include_note,  # app tokens see neither
        )

    @route.get(
        "/revenue",
        url_name="event_revenue",
        response=EventFinancialsSchema,
        throttle=UserDefaultThrottle(),
    )
    def get_event_revenue(
        self,
        event_id: UUID,
        year: int | None = None,
        month: t.Annotated[int | None, Query(ge=1, le=12)] = None,
        quarter: t.Annotated[int | None, Query(ge=1, le=4)] = None,
    ) -> revenue_aggregation.EventFinancials:
        """Per-event financials, all-time by default; optional year/month/quarter filter."""
        event = self.get_one(event_id)
        tz = revenue_aggregation.organization_timezone(event.organization)
        date_from, date_to = revenue_aggregation.resolve_period(year, month, quarter, tz, default_all_time=True)
        scope = revenue_aggregation.ReportScope(
            org=event.organization, event_id=event.id, date_from=date_from, date_to=date_to
        )
        return revenue_aggregation.event_financials(event, scope)

    # ---- Export ----

    @route.post(
        "/export-attendees",
        url_name="export_attendees",
        response={202: schema.FileExportSchema},
        permissions=[RequireScope("org:read"), EventPermission("manage_event")],
        throttle=ExportThrottle(),
    )
    def export_attendees(self, event_id: UUID) -> tuple[int, "FileExport"]:
        """Export attendee list as an Excel file (async).

        Triggers an async Celery task. Returns 202 with a FileExport resource
        that can be polled via GET /exports/{id} until the file is ready for
        download.
        Requires 'manage_event' permission.
        """
        event = self.get_one(event_id)
        return 202, ticket_service.start_attendee_export(event, requested_by=self.user())
