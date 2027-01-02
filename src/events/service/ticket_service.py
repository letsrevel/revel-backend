from __future__ import annotations

import typing as t
from collections import Counter
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F, Max, Q, QuerySet, Value
from django.db.models.functions import Greatest
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.compliance import enforcement as compliance
from events.exceptions import (
    BillingInfoRequiredError,
    StripeNotConnectedError,
    TicketAlreadyCancelledError,
)
from events.models import (
    Event,
    EventRSVP,
    MembershipTier,
    Organization,
    Payment,
    SeriesPass,
    Ticket,
    TicketTier,
)
from events.models.ticket import COMP_SALE_SOURCES, CancellationSource
from events.service import (
    capacity_waiver,
    checkbox_cleanup,
    day_member_notice,
    discount_code_service,
    small_business_scheme_service,
    ticket_group,
    tier_eligibility,
    venue_service,
)
from events.service.attendee_vat_service import get_effective_vat_rate
from events.service.held_pass_dates import store_ends_of_removed_tickets_after_commit
from events.service.offline_payment_state import is_offline_paid, record_offline_payment_kept
from events.service.pending_checkout import lock_for_cascade_delete
from events.service.seating.pricing import price_paid_is_admin_entered, recorded_or_resolved_price
from events.service.ticket_group import lock_tier_then_ticket as lock_tier_then_ticket  # re-exported
from events.service.waitlist_service import enqueue_waitlist_processing
from events.utils.coverage_lock import lock_row, lock_rows
from events.utils.refund_policy import (
    drop_unchanged_deadline_hours,
    effective_cancellation_deadline_minutes,
    sync_cancellation_deadline,
)
from events.utils.tier_pricing import ONLINE_MINIMUM
from events.utils.vat_category import ZERO_RATE_RULE_FIELDS, effective_vat_exemption_reason, is_paid_online
from webhooks.service import org_events

if t.TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import ManyRelatedManager

    from common.models import FileExport
    from events.schema import TicketTierCreateSchema, TicketTierUpdateSchema
    from events.service.event_manager import EventUserEligibility


# Translated messages exposed for HTTP mapping at the controller layer. Keeping
# them next to the typed exceptions lets the service own the canonical wording
# while the controller only maps the exception to a status code.
TICKET_ALREADY_CANCELLED_MESSAGE = _("Ticket already cancelled")
STRIPE_NOT_CONNECTED_MESSAGE = _("You must connect to Stripe first.")
BILLING_INFO_REQUIRED_MESSAGE = _(
    "Billing information is required for online payments with platform fees."
    " Please set your billing name, country and billing address"
    " in your organization's billing settings."
)


@dataclass
class TierRemainingTickets:
    """Remaining tickets for a specific tier.

    Attributes:
        tier_id: The tier's UUID.
        remaining: How many more tickets the user can purchase (None = unlimited).
            This is based on user's personal limit and event capacity.
        sold_out: Whether the tier itself is sold out (no inventory remaining).
            This is independent of remaining - a user might have personal quota
            but the tier could still be sold out.
    """

    tier_id: UUID
    remaining: int | None  # None = unlimited
    sold_out: bool = False
    can_purchase: bool = True


@dataclass
class UserEventStatus:
    """User's status for an event including tickets, RSVP, and purchase limits.

    ``event_remaining`` is the event-scoped per-user budget shared across every tier
    (``Event.max_tickets_per_user`` minus the user's held (non-cancelled) tickets across all
    tiers; None when the event sets no cap). It floors at 0 rather than going negative,
    which an organizer lowering the cap below what a buyer already holds would otherwise
    produce. It is the same term each tier's layered ``remaining`` folds in, exposed
    separately so callers can do cross-tier math (#901).
    """

    tickets: list[Ticket]
    rsvp: EventRSVP | None = None
    can_purchase_more: bool = True
    remaining_tickets: list[TierRemainingTickets] = dataclass_field(default_factory=list)
    event_remaining: int | None = None


def get_user_event_status(event: Event, user: RevelUser) -> UserEventStatus | EventUserEligibility:
    """Get user's current status for an event.

    Returns tickets, RSVP, and purchase limits for users who have already
    interacted with the event. For users with no interaction, returns
    eligibility information.

    Args:
        event: The event to check status for.
        user: The user to check.

    Returns:
        UserEventStatus if user has tickets or RSVP, otherwise EventUserEligibility.
    """
    from events.service.batch_ticket_service import BatchTicketService
    from events.service.batch_ticket_service.capacity import event_seats_available
    from events.service.event_manager import EventManager

    # Get all user's tickets for this event using the optimized full() queryset. Every row counts toward the
    # limits (a group holds N places); only ``tickets``, without the companions, is returned (#1770).
    all_tickets = list(
        Ticket.objects.full()
        .without_checkboxes()
        .with_group_members()
        .filter(event=event, user_id=user.id)
        .order_by("-created_at")
    )
    tickets = [tk for tk in all_tickets if not tk.is_group_companion]  # the user sees a group as one ticket

    has_active_tickets = any(t.status != Ticket.TicketStatus.CANCELLED for t in all_tickets)

    # What the user already holds, per tier and cart-wide, both counted off the ticket list
    # above: one snapshot rather than two independently-read counts, one query fewer, and
    # available early enough that the eligibility/RSVP returns below can report the event
    # budget too — the shape a first-time buyer gets otherwise carries no limits at all (#901).
    # Held = every non-cancelled status (future statuses count by default); see the BatchTicketService layered caps.
    user_ticket_counts: dict[UUID, int] = Counter(
        tk.tier_id for tk in all_tickets if tk.status != Ticket.TicketStatus.CANCELLED
    )
    user_event_count = sum(user_ticket_counts.values())  # cart-wide, invariant across tiers
    event_cap = event.max_tickets_per_user
    event_remaining = max(0, event_cap - user_event_count) if event_cap is not None else None

    if not has_active_tickets or not event.requires_ticket:
        # Check for RSVP (non-ticketed events)
        if rsvp := EventRSVP.objects.filter(event=event, user_id=user.id).first():
            return UserEventStatus(tickets=[], rsvp=rsvp, event_remaining=event_remaining)
        # No active tickets or RSVP - run eligibility check
        eligibility = EventManager(user, event).check_eligibility()
        if not eligibility.allowed or not tickets:
            eligibility.event_remaining = event_remaining
            return eligibility
        # User has only cancelled tickets but is eligible - fall through to show purchase capacity

    # Calculate event-level capacity remaining (once, to avoid N+1)
    # Uses effective_capacity (min of max_attendees and venue.capacity) and counts like the checkout
    event_capacity_remaining: int | None = None
    offer_only = False  # full for everybody else: the user's waitlist offer keeps the one place
    if (effective_cap := event.effective_capacity) > 0:
        free = event_seats_available(event, user, effective_cap, exclude_own_offer=False, lock_rows=False)
        holds_offer = capacity_waiver.holds_waitlist_offer(event, user)
        offer_only = holds_offer and free <= 0
        event_capacity_remaining = 0 if offer_only else max(0, free + holds_offer)

    # Get eligible tiers (can purchase) and all visible tiers for this user
    eligible_tiers = tier_eligibility.get_eligible_tiers(event, user)
    eligible_tier_ids = {t.id for t in eligible_tiers}
    waived = set() if user_event_count else capacity_waiver.waived_tier_ids(event, user, eligible_tiers)
    offered = capacity_waiver.offer_tier_ids(event, user, eligible_tiers) if offer_only else set()
    visible_tiers = list(TicketTier.objects.for_visible_event(event, user))

    remaining_list: list[TierRemainingTickets] = []

    for tier in visible_tiers:
        is_eligible = tier.id in eligible_tier_ids
        if is_eligible:
            tier_sold_out = tier.total_quantity is not None and (tier.total_quantity - tier.quantity_sold) <= 0
            capacity = event_capacity_remaining
            if tier.id in waived and (tier_sold_out or capacity == 0):
                capacity, tier_sold_out = 1, False  # the invitation's one ticket over the limit
            elif tier.id in offered:
                capacity = 1
            service = BatchTicketService(event, tier, user)
            remaining = service.get_remaining_tickets(
                tier,
                event_capacity_remaining=capacity,
                user_tier_count=user_ticket_counts.get(tier.id, 0),
                user_event_count=user_event_count,
            )
            remaining_list.append(
                TierRemainingTickets(tier_id=tier.id, remaining=remaining, sold_out=tier_sold_out, can_purchase=True)
            )
        else:
            remaining_list.append(
                TierRemainingTickets(tier_id=tier.id, remaining=None, sold_out=False, can_purchase=False)
            )

    # can_purchase_more is True if any eligible tier has remaining quota AND is not sold out
    can_purchase = any(
        r.can_purchase and (r.remaining is None or r.remaining > 0) and not r.sold_out for r in remaining_list
    )

    return UserEventStatus(
        tickets=tickets,
        can_purchase_more=can_purchase,
        remaining_tickets=remaining_list,
        event_remaining=event_remaining,
    )


def _reject_series_pass_ticket(ticket: Ticket) -> None:
    """400 when a per-ticket payment/cancellation flow is pointed at a series-pass ticket.

    Pass tickets carry no per-ticket payment of their own — confirmation, cancellation
    and refunds must go through the pass-level endpoints so the pass and its counters
    stay consistent.

    Raises:
        HttpError 400: If the ticket was materialized from a series pass.
    """
    if ticket.held_pass_id is not None:
        raise HttpError(400, str(_("This ticket is part of a series pass. Manage it through the series pass instead.")))


def _lock_with_status(
    ticket: Ticket, expected: Ticket.TicketStatus, payment_methods: t.Collection[TicketTier.PaymentMethod]
) -> tuple[Ticket, list[Ticket]]:
    """Lock ``ticket`` in the global lock order and check that it still has the ``expected`` status.

    The caller's instance was loaded without a lock, so its status (and its tier's payment method) may be
    stale. Any ``Payment`` of the ticket is locked first, then the tier and the ticket
    (``lock_tier_then_ticket`` reads it again with these filters). For a group (#1770), whatever member
    ``ticket`` is, the payments, tier and tickets of the whole group are locked and the lead is checked.

    Returns:
        The locked ticket (the lead of its group) and the locked companions (none for a single ticket).

    Raises:
        HttpError 409: If the ticket changed since the caller loaded it.
    """
    # Lock by pk only, so the tier is always locked; then check the locked row (fresh, under both locks).
    _payments, current, companions = ticket_group.lock_group(ticket, "tier")
    if current is None or current.status != expected or current.tier.payment_method not in payment_methods:
        raise HttpError(409, str(_("This ticket has changed. Reload the page and try again.")))
    return current, companions


@transaction.atomic
def confirm_ticket_payment(ticket: Ticket, price_paid: Decimal | None = None) -> Ticket:
    """Confirm payment for a pending offline/at-the-door ticket and activate it.

    Args:
        ticket: The ticket to confirm. Must have tier prefetched via select_related.
        price_paid: Amount paid. Required for PWYC tiers that don't already have a
            recorded price. Optional as an override for PWYC tiers that already have
            a price (e.g. set during batch checkout). Forbidden for fixed-price tiers.

    Returns:
        The re-fetched ticket with full() relations for serialization.

    Note:
        price_paid is intentionally not validated against the tier's pwyc_min/pwyc_max
        bounds. Admins are trusted to override these limits when confirming payment
        (e.g. accepting a lower amount or granting a discount).

    Raises:
        HttpError 400: If the ticket belongs to a series pass, price_paid is missing
            for PWYC without existing price, or provided for fixed-price. A price given for a complimentary
            ticket is ignored: it keeps (or gets back) its 0.00.
        HttpError 409: If the ticket is no longer pending, or its tier is no longer offline or at the door.
    """
    _reject_series_pass_ticket(ticket)
    ticket, companions = _lock_with_status(
        ticket,
        Ticket.TicketStatus.PENDING,
        (TicketTier.PaymentMethod.OFFLINE, TicketTier.PaymentMethod.AT_THE_DOOR),
    )

    # Only an admin-entered price (PWYC) may be supplied or overwritten here; a resolved
    # one belongs to the sale (spec §5.5).
    # A comp's 0.00 is resolved too (#1961). A typed price on a comp is ignored, not refused: the dashboard
    # asks for a price on every PWYC ticket, and a refusal would leave the comp unconfirmable there.
    is_comp = ticket.sale_source in COMP_SALE_SOURCES
    is_pwyc = price_paid_is_admin_entered(ticket.tier) and not is_comp

    if not is_pwyc and not is_comp and price_paid is not None:
        raise HttpError(400, str(_("Price paid is not allowed for fixed-price tiers.")))

    if is_pwyc and price_paid is None and ticket.price_paid is None:
        raise HttpError(400, str(_("Price paid is required for Pay What You Can tiers.")))

    update_fields = ["status"]

    ticket.status = Ticket.TicketStatus.ACTIVE

    if is_pwyc and price_paid is not None:
        ticket.price_paid = price_paid
        update_fields.append("price_paid")
    elif is_comp and ticket.price_paid is None:
        # A comp that an older release unconfirmed (it cleared the price on a PWYC tier): restore its 0.00.
        ticket.price_paid = Decimal("0.00")
        update_fields.append("price_paid")

    ticket.save(update_fields=update_fields)
    # A group is confirmed as one (#1770): the money is the lead's, the companions just become ACTIVE.
    activated = ticket_group.move_companions(companions, Ticket.TicketStatus.PENDING, Ticket.TicketStatus.ACTIVE)
    org_events.emit_tickets_sold([ticket, *activated])  # source: the tier payment method

    # Re-fetch with full() to include all related objects for serialization
    return ticket_group.lead_with_members(ticket)  # the lead, whichever member was given


@transaction.atomic
def unconfirm_ticket_payment(ticket: Ticket) -> Ticket:
    """Revert a confirmed offline ticket back to pending status.

    ``price_paid`` is cleared only where it is admin-entered — the mirror of the rule
    ``confirm_ticket_payment`` applies, asked of the same helper
    (:func:`events.service.seating.pricing.price_paid_is_admin_entered`). Clearing a
    *resolved* price instead silently mis-reported revenue and capped refunds at the
    wrong number, because confirm refuses to accept a price for a non-PWYC tier and so
    could never put it back (spec §5.5).

    Args:
        ticket: The ticket to unconfirm. Must be ACTIVE with OFFLINE payment method,
            with ``tier`` prefetched via select_related.

    Returns:
        The re-fetched ticket with full() relations for serialization.

    Raises:
        HttpError 400: If the ticket belongs to a series pass.
        HttpError 409: If the ticket is no longer active (for example, it was checked in or cancelled), or its
            tier is no longer offline, or it is a complimentary ticket (a box-office or invitation comp, #1961):
            no payment was taken, so there is none to undo.
    """
    _reject_series_pass_ticket(ticket)
    if ticket.sale_source in COMP_SALE_SOURCES:  # never changes after creation (editable=False): no lock needed
        raise HttpError(409, str(_("A complimentary ticket has no payment to undo.")))
    ticket, companions = _lock_with_status(ticket, Ticket.TicketStatus.ACTIVE, (TicketTier.PaymentMethod.OFFLINE,))
    if any(c.status != Ticket.TicketStatus.ACTIVE for c in companions):  # a member is in already (or gone)
        raise HttpError(409, str(_("This ticket has changed. Reload the page and try again.")))

    ticket.status = Ticket.TicketStatus.PENDING
    update_fields = ["status"]
    if price_paid_is_admin_entered(ticket.tier):
        ticket.price_paid = None
        update_fields.append("price_paid")
    ticket.save(update_fields=update_fields)
    ticket_group.move_companions(companions, Ticket.TicketStatus.ACTIVE, Ticket.TicketStatus.PENDING)

    # Re-fetch with full() to include all related objects for serialization
    return ticket_group.lead_with_members(ticket)  # the lead, whichever member was given


def _assert_zero_rate_has_exemption_reason(tier: TicketTier, org: Organization) -> None:
    """Require a VAT exemption reason for a paid online 0% tier of an invoicing organization.

    Free and offline tiers are never invoiced, so they are exempt.

    Raises:
        HttpError 422: If the org invoices attendees, the tier is paid online, its effective VAT rate
            is 0 and neither the tier nor the org has an exemption reason.
    """
    # The payload is dumped with ``mode="json"``, so the unsaved tier's ``vat_rate`` may still be a str.
    if tier.vat_rate is not None:
        tier.vat_rate = Decimal(tier.vat_rate)
    # Whether or not it invoices: a small-business organizer must never charge VAT at checkout (#1244).
    small_business_scheme_service.assert_tier_rate_allowed(tier, org)
    if org.invoicing_mode == Organization.InvoicingMode.NONE or not is_paid_online(tier):
        return
    if get_effective_vat_rate(tier, org) == 0 and not effective_vat_exemption_reason(tier, org):
        raise HttpError(422, str(_("A VAT exemption reason is required for a ticket tier with a 0% VAT rate.")))


@transaction.atomic
def create_ticket_tier(
    event: Event, payload: "TicketTierCreateSchema", *, confirming_user: RevelUser | None = None
) -> TicketTier:
    """Create a ticket tier from a typed payload, validating online prerequisites and M2M restrictions.

    Args:
        event: The event for this ticket tier.
        payload: The validated ``TicketTierCreateSchema`` payload.
        confirming_user: Who may confirm the day member notice; None for an app token.

    Returns:
        The newly-created tier, re-fetched via ``with_venue_and_sector()`` for serialization.

    Raises:
        StripeNotConnectedError: When the tier is online-payment but the org has no Stripe Connect.
        BillingInfoRequiredError: When the tier is online-payment with platform fees and the
            org has incomplete billing info.
        HttpError 404: If any provided membership tier ID is invalid or belongs to another org.
        DayMemberContactRequiredError, DayMemberNoticeRequiredError: see ``enforce_tier_rules``.

    Note:
        ``category_prices`` semantics mirror ``update_ticket_tier``: null/omitted leaves the
        field at its model default (an empty map), an empty object is the same thing, and a
        non-empty object is stored as-is for ``TicketTier.clean()`` to validate.

        ``mode="json"`` is used when dumping the payload so nested Pydantic models
        (e.g. ``refund_policy``) and ``Decimal`` are coerced to JSON-serializable primitives;
        the JSONField's default encoder relies on this during ``full_clean()``.
    """
    check_online_tier_prerequisites(event.organization, payload.payment_method)

    payload_dict = payload.model_dump(exclude_unset=True, mode="json")
    notice_version = payload_dict.pop("day_member_notice_version", None)
    restricted_to_membership_tiers_ids = payload_dict.pop("restricted_to_membership_tiers_ids", None)
    excluded_membership_tiers_ids = payload_dict.pop("excluded_membership_tiers_ids", None)
    _drop_null_category_prices(payload_dict)
    sync_cancellation_deadline(payload_dict)
    # Before the write: a handled exception does not roll back under ATOMIC_REQUESTS.
    new_tier = TicketTier(event=event, **payload_dict)
    compliance.assert_tier_allowed(new_tier)
    _assert_zero_rate_has_exemption_reason(new_tier, event.organization)

    # Append new tiers at the bottom of the list unless the caller pinned an explicit
    # position. Model ordering is ["event", "display_order", "name"], so a new tier left
    # at order 0 would sort to the top (see #514). ``display_order`` is Optional: None or
    # omitted means "append". We lock the event row first so concurrent creates for the
    # same event serialize and cannot read the same max (CR3); ATOMIC_REQUESTS keeps the
    # lock until the request commits, after the tier is persisted below.
    if payload_dict.get("display_order") is None:
        Event.objects.select_for_update().filter(pk=event.pk).first()
        current_max = TicketTier.objects.filter(event=event).aggregate(m=Max("display_order"))["m"]
        payload_dict["display_order"] = 0 if current_max is None else current_max + 1
    if new_tier.people_per_ticket > 1:  # the group check in clean() locks the Event: take it before the venue (#1770)
        lock_row(Event, event.pk)
    # After the event lock (checkout locks Event, then VenueSector), before the insert: see lock_venue_link (#1814).
    venue_service.lock_venue_link(
        event.organization_id, venue_id=payload_dict.get("venue_id"), sector_id=payload_dict.get("sector_id")
    )

    # Create the ticket tier (save() will call full_clean() automatically)
    tier = TicketTier.objects.create(event=event, **payload_dict)

    changed = _apply_membership_tier_links(
        tier, restricted_to_membership_tiers_ids, excluded_membership_tiers_ids, event.organization
    )
    if changed:
        # Validate M2M relationships (TicketTier.clean() checks membership tiers and purchasable_by logic)
        tier.full_clean()
    day_member_notice.enforce_tier_rules(tier, old_limit=None, version=notice_version, user=confirming_user)

    return TicketTier.objects.with_venue_and_sector().get(pk=tier.pk)


GROUP_FIELDS = ("people_per_ticket", "require_guest_names")  # non-null columns


def _drop_null_category_prices(payload_dict: dict[str, t.Any]) -> None:
    """Remove an explicit-null ``category_prices`` from a dumped tier payload, in place.

    ``category_prices`` is a real model field, so leaving it in the dict would let the generic
    ``setattr``/``create`` path write it directly — erasing the None-vs-omitted distinction and,
    since the column is NOT NULL, blowing up on a null. Dropping the null here means null and
    omitted both mean "leave it alone", while ``{}`` survives and clears the map.

    Args:
        payload_dict: The ``model_dump(exclude_unset=True)`` output, mutated in place.
    """
    if payload_dict.get("category_prices") is None:
        payload_dict.pop("category_prices", None)


@transaction.atomic
def reorder_ticket_tiers(event: Event, tier_ids: list[UUID]) -> None:
    """Reorder ticket tiers for an event by setting display_order from the list position.

    Args:
        event: The event whose tiers are being reordered.
        tier_ids: Ordered list of tier UUIDs representing the desired display order.

    Raises:
        HttpError 400: If tier_ids don't match the event's tiers exactly.
    """
    existing_ids = set(TicketTier.objects.filter(event=event).values_list("id", flat=True))

    if set(tier_ids) != existing_ids:
        raise HttpError(400, str(_("Tier IDs must match all tiers for this event exactly.")))

    tiers_to_update = []
    for index, tier_id in enumerate(tier_ids):
        tier = TicketTier(pk=tier_id, display_order=index)
        tiers_to_update.append(tier)

    TicketTier.objects.bulk_update(tiers_to_update, ["display_order"])


def _assert_online_minimum(tier: TicketTier) -> None:
    """Refuse an ONLINE tier below the online minimum when a PATCH touches price or method, or resumes sales (#1629).

    The price may still be the JSON string of the payload here, so it goes through ``Decimal``.

    ``TicketTierUpdateSchema`` cannot do it: its ``payment_method`` and ``price`` defaults hide the stored values.
    The rule is not in ``TicketTier.clean`` so that a legacy row stays editable and can be duplicated.
    """
    if (
        tier.payment_method == TicketTier.PaymentMethod.ONLINE
        and tier.price is not None
        and Decimal(tier.price) < ONLINE_MINIMUM
    ):
        message = str(_("Minimum price for ONLINE payments is {}.")).format(ONLINE_MINIMUM)
        raise DjangoValidationError({"price": message})


@transaction.atomic
def update_ticket_tier(
    tier: TicketTier, payload: "TicketTierUpdateSchema", *, confirming_user: RevelUser | None = None
) -> TicketTier:
    """Update a ticket tier from a typed payload, validating online prerequisites and M2M restrictions.

    Args:
        tier: The ``TicketTier`` instance to update.
        payload: The validated ``TicketTierUpdateSchema`` payload.
        confirming_user: Who may confirm the day member notice; None for an app token.

    Returns:
        The updated tier, re-fetched via ``with_venue_and_sector()`` for serialization.

    Raises:
        StripeNotConnectedError: When transitioning to online payment, or resuming a paused online tier,
            but the org has no Stripe Connect.
        BillingInfoRequiredError: When transitioning to online payment, or resuming a paused online tier,
            with platform fees but the org has incomplete billing info.
        django.core.exceptions.ValidationError: If the update leaves an ONLINE tier below the online minimum (400).
        HttpError 404: If any provided membership tier ID is invalid or belongs to another org.
        DayMemberContactRequiredError, DayMemberNoticeRequiredError: see ``enforce_tier_rules``.

    Note:
        ``restricted_to_membership_tiers_ids`` and ``excluded_membership_tiers_ids`` semantics:
            - non-empty list -> replace all links
            - empty list     -> clear all links
            - omitted (None) -> preserve existing links

        ``category_prices`` follows the same three-way contract:
            - non-empty map  -> replace the whole map
            - empty map      -> clear all category prices
            - omitted (None) -> preserve the existing map

        ``mode="json"`` see ``create_ticket_tier`` above.
    """
    # Lock order SeriesPass -> TicketTier (docs/engineering-notes.md, "Lock order"). The caller's ``tier`` may be
    # stale: the locked row below is the one that every check and write after it uses (#1628).
    lock_rows(SeriesPass, set(tier.series_pass_links.values_list("series_pass_id", flat=True)))
    locked = (
        TicketTier.objects.select_for_update(no_key=True, of=("self",))
        .select_related("event__organization")
        .filter(pk=tier.pk)
        .first()
    )
    if locked is None:
        raise Http404
    tier = locked
    old_limit = tier.max_tickets_per_user

    payload_dict = payload.model_dump(exclude_unset=True, mode="json")
    notice_version = payload_dict.pop("day_member_notice_version", None)
    restricted_to_membership_tiers_ids = payload_dict.pop("restricted_to_membership_tiers_ids", None)
    excluded_membership_tiers_ids = payload_dict.pop("excluded_membership_tiers_ids", None)
    _drop_null_category_prices(payload_dict)
    drop_unchanged_deadline_hours(
        payload_dict,
        effective_cancellation_deadline_minutes(tier.cancellation_deadline_minutes, tier.cancellation_deadline_hours),
    )
    sync_cancellation_deadline(payload_dict)
    payload_dict = {k: v for k, v in payload_dict.items() if v is not None or k not in GROUP_FIELDS}  # null = keep
    if payload_dict.get("people_per_ticket", tier.people_per_ticket) > 1:
        # The group check in clean() locks the Event: take it before the venue, as update_event does (#1770).
        lock_row(Event, tier.event_id)
    # After the tier lock, before the write: a venue or sector delete must not slip in under the new link (#1814).
    venue_service.lock_venue_link(
        tier.event.organization_id, venue_id=payload_dict.get("venue_id"), sector_id=payload_dict.get("sector_id")
    )

    # Resuming a paused tier is the other way to put an ONLINE tier on sale (the Eventbrite import
    # creates paid tiers paused when the org has no Stripe Connect), so gate it like a create (#945):
    # both the Stripe prerequisites here and the country payment-channel gate below.
    # ``payload.payment_method`` defaults to OFFLINE on the schema, so only ``payload_dict`` (built
    # with ``exclude_unset``) can tell a sent value from the default; fall back to the stored one.
    resuming = payload.sales_paused is False and tier.sales_paused
    # A sent method that equals the stored one is no change: a client may send it back with every edit, and an
    # organization that lost Stripe must still be able to save an ONLINE tier (#1628).
    method_changed = "payment_method" in payload_dict and payload_dict["payment_method"] != tier.payment_method
    if method_changed or resuming:
        effective_method = TicketTier.PaymentMethod(payload_dict.get("payment_method", tier.payment_method))
        check_online_tier_prerequisites(tier.event.organization, effective_method)

    was_allowed = compliance.tier_channel_decision(tier).allowed

    # Update regular fields
    for field, value in payload_dict.items():
        setattr(tier, field, value)

    # Resuming sales counts as a create for the country gate (as for Stripe prerequisites,
    # #945): a paused tier on a blocked channel may be edited, but not put back on sale.
    compliance.assert_tier_allowed(tier, was_allowed=was_allowed or resuming)
    # Only when the payload touches the VAT setup, or puts the tier back on sale: a legacy 0% tier
    # without a reason stays editable otherwise.
    if payload_dict.keys() & ZERO_RATE_RULE_FIELDS or resuming:
        _assert_zero_rate_has_exemption_reason(tier, tier.event.organization)

    # Resuming puts the tier back on sale, so it gets the minimum too, like the Stripe and zero-rate checks above.
    if payload_dict.keys() & {"price", "payment_method"} or resuming:
        _assert_online_minimum(tier)

    # Membership-tier links go BEFORE the save so its full_clean() sees them: one PATCH may switch
    # MEMBERS + restricted[X] to NON_MEMBERS + restricted[] + excluded[X]. A ValidationError rolls
    # the M2M writes back (@transaction.atomic).
    was_restricted = tier.restricted_to_membership_tiers.exists()
    links_changed = _apply_membership_tier_links(
        tier, restricted_to_membership_tiers_ids, excluded_membership_tiers_ids, tier.event.organization
    )
    if restricted_to_membership_tiers_ids and not was_restricted:
        # Any restriction is stricter than a series pass (#1341); clean() cannot see the old links.
        tier.assert_covers_series_passes(field="restricted_to_membership_tiers_ids")

    if payload_dict:
        # save() will call full_clean() automatically via TimeStampedModel
        # updated_at too: the #1772 data fix uses it as its cutoff, and an edit is a change.
        tier.save(update_fields=[*payload_dict.keys(), "updated_at"])
    elif links_changed:
        # Validate M2M relationships (TicketTier.clean() checks membership tiers and purchasable_by logic)
        tier.full_clean()
    day_member_notice.enforce_tier_rules(tier, old_limit=old_limit, version=notice_version, user=confirming_user)

    return TicketTier.objects.with_venue_and_sector().get(pk=tier.pk)


@transaction.atomic
def delete_tickets(tickets: QuerySet[Ticket]) -> None:
    """Delete tickets (the Django admin delete); their payments cascade and their tier capacity comes back.

    A CANCELLED ticket already gave its slot back, so only the other tickets release one. The unfinished
    checkouts end as in ``ticket_tier_deletion_service.delete_ticket_tier``. Lock order: Payment, then every tier
    of the selection, then ticket, then DiscountCode (``lock_for_cascade_delete``, ``lock_tier_then_ticket``). The
    tiers are all locked before the discount release, so a mixed selection keeps the global order. The selection
    grows to every member of each selected group (#1770), then it is fixed once, before the first lock, as a list
    of pks. A filter of the admin changelist is not run again, so a ticket that changes status later cannot drop
    out of a lock or the delete. The decrement is floored at zero.
    """
    pks = list(tickets.order_by().values_list("pk", flat=True))
    # A group (#1770) goes as one: deleting its lead alone would leave companions that point at a missing lead.
    group_ids = list(
        Ticket.objects.filter(pk__in=pks, group_id__isnull=False).order_by().values_list("group_id", flat=True)
    )
    if group_ids:
        pks = list(Ticket.objects.filter(Q(pk__in=pks) | Q(group_id__in=group_ids)).values_list("pk", flat=True))
    selection = Ticket.objects.filter(pk__in=pks)
    lock_for_cascade_delete(
        selection, tiers=TicketTier.objects.filter(pk__in=selection.values("tier_id")), lock_tickets=True
    )
    locked = lock_tier_then_ticket(selection)
    store_ends_of_removed_tickets_after_commit(selection)  # dates the clean-up of a kept pass (#2100)
    holding = Counter(
        ticket.tier_id for ticket in locked if ticket.tier_id and ticket.status != Ticket.TicketStatus.CANCELLED
    )
    for tier_id, count in sorted(holding.items()):
        TicketTier.objects.filter(pk=tier_id).update(quantity_sold=Greatest(F("quantity_sold") - count, Value(0)))
    Ticket.objects.filter(pk__in=[ticket.pk for ticket in locked]).delete()
    # Only an unfinished checkout takes its answers with it (#2071).
    checkbox_cleanup.delete_orphaned_acceptances(
        [ticket.checkbox_acceptance_id for ticket in locked if ticket.status == Ticket.TicketStatus.PENDING]
    )
    for event_id in sorted({ticket.event_id for ticket in locked if ticket.tier_id in holding}):
        enqueue_waitlist_processing(event_id)


def _set_tier_membership_links(
    manager: "ManyRelatedManager[MembershipTier, t.Any]", membership_tier_ids: list[UUID], organization: "Organization"
) -> None:
    """Validate membership tier IDs against the organization, then set them on a tier's M2M.

    Does not run ``full_clean()``; the caller validates once after all links are set.

    Raises:
        HttpError 404: If any ID is unknown or belongs to a different organization.
    """
    # STANDARD only: TEMPORARY tiers are never held on an access row, so they cannot gate or exclude buyers.
    membership_tiers = MembershipTier.objects.standard().filter(id__in=membership_tier_ids, organization=organization)

    if membership_tiers.count() != len(set(membership_tier_ids)):
        raise HttpError(
            404,
            str(_("One or more membership tier IDs are invalid or don't belong to the event's organization.")),
        )

    manager.set(membership_tiers)


def _apply_membership_tier_links(
    tier: TicketTier,
    restricted_ids: list[UUID] | None,
    excluded_ids: list[UUID] | None,
    organization: "Organization",
) -> bool:
    """Apply restricted/excluded membership-tier links (non-empty replaces, [] clears, None keeps).

    Returns:
        True if any link was written, i.e. the tier needs re-validating.
    """
    changed = False
    for manager, ids in (
        (tier.restricted_to_membership_tiers, restricted_ids),
        (tier.excluded_membership_tiers, excluded_ids),
    ):
        if ids is None:
            continue
        if ids:
            _set_tier_membership_links(manager, ids, organization)
        else:
            manager.clear()
        changed = True
    return changed


def check_online_payment_prerequisites(org: "Organization") -> None:
    """Validate that an organization may sell anything online.

    Shared by the ticket-tier gate below and the subscription-plan gate in
    ``subscription.lifecycle``: both must keep the monthly platform-fee invoice
    issuable, so neither may go online without Stripe Connect or (when platform
    fees apply) complete billing info.

    Args:
        org: The owning organization.

    Raises:
        StripeNotConnectedError: If Stripe Connect is not enabled on the organization.
        BillingInfoRequiredError: If platform fees are non-zero but billing info is incomplete.
    """
    if not org.is_stripe_connected:
        raise StripeNotConnectedError

    has_platform_fees = org.platform_fee_percent > 0 or org.platform_fee_fixed > 0
    missing_billing = not org.vat_country_code or not org.billing_address_text() or not org.billing_name
    if has_platform_fees and missing_billing:
        raise BillingInfoRequiredError


def check_online_tier_prerequisites(org: "Organization", payment_method: TicketTier.PaymentMethod) -> None:
    """Validate prerequisites for creating/updating an online-payment ticket tier.

    Args:
        org: The owning organization.
        payment_method: The tier's payment method.

    Raises:
        StripeNotConnectedError: If Stripe Connect is not enabled on the organization.
        BillingInfoRequiredError: If platform fees are non-zero but billing info is incomplete.
    """
    if payment_method != TicketTier.PaymentMethod.ONLINE:
        return

    check_online_payment_prerequisites(org)


def _cancel_offline_ticket_core(
    ticket: Ticket, *, cancelled_by: RevelUser, reason: str, companions: list[Ticket] | None = None
) -> None:
    """Apply the shared cancellation primitive: tier decrement + ticket cancel fields + waitlist enqueue.

    This mutates ``ticket`` in place (status, cancelled_at, cancelled_by, cancellation_source, cancellation_reason).
    Call it inside a ``transaction.atomic()`` block (``cancel_offline_ticket`` / ``mark_offline_ticket_refunded`` /
    ``admin_cancel_ticket``) with the tier and ticket rows locked (``lock_tier_then_ticket``): no double-decrement.

    The tier decrement is floored at zero (``ticket_group.release_places``), so the counter can never drop
    below zero (race-safe and floor-safe). ``companions`` are the locked other members of a group (#1770):
    they are cancelled with the lead and their places go back with it.
    """
    now = timezone.now()
    # Before the status flips: ``is_offline_paid`` reads the pre-cancel status.
    record_offline_payment_kept(ticket)
    cancelled_companions = ticket_group.cancel_companions(
        companions or [], cancelled_by=cancelled_by, source=CancellationSource.ORGANIZER, reason=reason, now=now
    )
    released = 1 + cancelled_companions
    ticket._companions_cancelled = cancelled_companions  # type: ignore[attr-defined]  # the waitlist signal reads it
    ticket_group.release_places(ticket.tier_id, released)

    was_pending = ticket.status == Ticket.TicketStatus.PENDING
    ticket.status = Ticket.TicketStatus.CANCELLED
    ticket.cancelled_at = now
    ticket.cancelled_by = cancelled_by
    ticket.cancellation_source = CancellationSource.ORGANIZER
    ticket.cancellation_reason = reason
    ticket.save(
        update_fields=[
            "status",
            "cancelled_at",
            "cancelled_by",
            "cancellation_source",
            "cancellation_reason",
            "offline_refund_amount",
        ]
    )

    if was_pending:
        # Unfinished checkout: give the code's use back (after the tier lock). A confirmed ticket keeps it.
        discount_code_service.release_discount_uses([ticket.discount_code_id])

    enqueue_waitlist_processing(ticket.event_id)
    if not was_pending or org_events.was_sold(ticket):  # Never sold: no ticket.cancelled.
        org_events.emit_ticket_cancelled(ticket, "organizer")


@transaction.atomic
def cancel_offline_ticket(
    ticket: Ticket,
    *,
    cancelled_by: RevelUser,
    reason: str | None = None,
) -> Ticket:
    """Cancel an offline/at-the-door ticket and record organizer audit fields.

    The Payment (if any), the tier and then the ticket row are locked inside the atomic
    block (``Payment -> TicketTier -> Ticket``) so concurrent cancel/refund requests
    serialize on the row locks and cannot both pass the status check and
    double-decrement ``TicketTier.quantity_sold``.

    Args:
        ticket: The ticket to cancel.
        cancelled_by: The organizer performing the cancellation.
        reason: Optional free-text cancellation reason.

    Returns:
        The re-fetched ticket via ``full()`` for response serialization.

    Raises:
        TicketAlreadyCancelledError: If the ticket is already CANCELLED.
        HttpError 400: If the ticket belongs to a series pass.
    """
    _reject_series_pass_ticket(ticket)

    # Lock order: Payment -> TicketTier -> Ticket (docs/engineering-notes.md), like mark_offline_ticket_refunded.
    # A group (#1770) is cancelled as one, whichever member is given: all its rows are locked.
    _payments, locked_ticket, companions = ticket_group.lock_group(ticket, "tier")
    if locked_ticket is None:  # a reclaim deleted the ticket while we waited on the Payment lock
        raise TicketAlreadyCancelledError
    if locked_ticket.status == Ticket.TicketStatus.CANCELLED:
        raise TicketAlreadyCancelledError

    _cancel_offline_ticket_core(locked_ticket, cancelled_by=cancelled_by, reason=reason or "", companions=companions)

    return ticket_group.lead_with_members(locked_ticket)  # the lead (#1770)


def _resolve_offline_refund_amount(ticket: Ticket, refund_amount: Decimal | None) -> Decimal | None:
    """Resolve the amount to record as refunded for a manual offline/at-the-door refund.

    A never-paid ticket has nothing to refund (omitted -> ``None``; explicit non-zero ->
    rejected). A paid ticket defaults to the collected amount (``price_paid``, else the
    seat's resolved price — see ``recorded_or_resolved_price``); an explicit amount enables
    partial refunds and must be in [0, collected]. Call before cancelling (reads pre-cancel
    status).

    Raises:
        HttpError 400: Explicit ``refund_amount`` out of range, or non-zero for a never-paid ticket.
    """
    if not is_offline_paid(ticket):
        # Nothing was ever collected — a refund of zero records nothing; a positive amount is invalid.
        if refund_amount:
            raise HttpError(400, str(_("Cannot refund a ticket that was never paid.")))
        return None
    collected = recorded_or_resolved_price(ticket.tier, ticket.seat, ticket.price_paid)
    if refund_amount is None:
        return collected
    if refund_amount < Decimal("0") or refund_amount > collected:
        raise HttpError(
            400,
            str(_("Refund amount must be between 0 and the amount paid (%(amount)s).")) % {"amount": collected},
        )
    return refund_amount


@transaction.atomic
def mark_offline_ticket_refunded(
    ticket: Ticket,
    *,
    cancelled_by: RevelUser,
    reason: str | None = None,
    refund_amount: Decimal | None = None,
) -> Ticket:
    """Mark a manual offline/at-the-door ticket as refunded and cancel it.

    Layers a ``Payment`` refund mutation on top of the shared cancellation primitive.
    Tickets without an associated ``Payment`` are still cancelled (nothing to refund) — a
    valid manual flow. The refunded amount is recorded on ``Ticket.offline_refund_amount``
    so it is picked up by the revenue aggregation engine. The ticket and payment rows are re-fetched with
    ``select_for_update`` inside the atomic block so concurrent cancel/refund requests
    serialize on the row locks and cannot double-apply side effects.

    Args:
        ticket: The ticket to refund.
        cancelled_by: The organizer performing the refund.
        reason: Optional free-text cancellation reason.
        refund_amount: Explicit amount refunded (enables partial refunds). When omitted,
            defaults to the amount paid (``price_paid`` or tier price) for paid tickets.

    Returns:
        The re-fetched ticket via ``full()`` for response serialization.

    Raises:
        TicketAlreadyCancelledError: If the ticket is already CANCELLED.
        HttpError 400: If the ticket belongs to a series pass, or ``refund_amount``
            is negative or exceeds the amount paid.
    """
    _reject_series_pass_ticket(ticket)

    # ``seat`` is deliberately *not* joined here: it is nullable, so select_related would
    # make it the nullable side of an outer join and Postgres rejects FOR UPDATE on that.
    # _resolve_offline_refund_amount lazy-loads it instead — at most one extra query, and
    # only for a seated ticket, on a single-row request path.
    # Lock order: Payment -> TicketTier -> Ticket (docs/engineering-notes.md).
    # A group (#1770) is refunded as one, whichever member is given: the money is the lead's.
    locked_payments, locked_ticket, companions = ticket_group.lock_group(ticket, "tier")
    if locked_ticket is None:  # a reclaim deleted the ticket while we waited on the Payment lock
        raise TicketAlreadyCancelledError
    locked_payment = next((p for p in locked_payments if p.ticket_id == locked_ticket.pk), None)
    if locked_ticket.status == Ticket.TicketStatus.CANCELLED:
        raise TicketAlreadyCancelledError

    # Resolve before cancelling — it depends on the pre-cancellation (paid) status.
    resolved_refund = _resolve_offline_refund_amount(locked_ticket, refund_amount)

    _cancel_offline_ticket_core(locked_ticket, cancelled_by=cancelled_by, reason=reason or "", companions=companions)

    if resolved_refund is not None:
        locked_ticket.offline_refund_amount = resolved_refund
        locked_ticket.save(update_fields=["offline_refund_amount"])

    if locked_payment is not None:
        locked_payment.status = Payment.PaymentStatus.REFUNDED
        locked_payment.refund_amount = resolved_refund if resolved_refund is not None else locked_payment.amount
        locked_payment.refund_status = Payment.RefundStatus.SUCCEEDED
        locked_payment.refunded_at = timezone.now()
        locked_payment.save(update_fields=["status", "refund_amount", "refund_status", "refunded_at"])
    org_events.emit_offline_ticket_refunded(locked_ticket, resolved_refund)

    return ticket_group.lead_with_members(locked_ticket)  # the lead (#1770)


def start_attendee_export(event: Event, requested_by: RevelUser) -> "FileExport":
    """Create a ``FileExport`` record for an attendee-list export and dispatch the export task.

    Args:
        event: The event whose attendee list should be exported.
        requested_by: The user requesting the export (recorded on the FileExport).

    Returns:
        The newly-created ``FileExport`` in PENDING state.
    """
    from common.models import FileExport
    from events.tasks import generate_attendee_export_task

    export = FileExport.objects.create(
        requested_by=requested_by,
        export_type=FileExport.ExportType.ATTENDEE_LIST,
        parameters={"event_id": str(event.id)},
    )
    # Defer dispatch until after the surrounding transaction commits so the
    # worker can SELECT the FileExport row. Consistent with the questionnaire
    # export pattern.
    transaction.on_commit(lambda: generate_attendee_export_task.delay(str(export.id)))
    return export
