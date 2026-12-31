"""Service for batch ticket purchases with seat selection support."""

import dataclasses
import typing as t
from decimal import Decimal
from uuid import UUID

import structlog
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.service.account_erasure import lock_account_for_checkout
from events.compliance import enforcement as compliance
from events.exceptions import GuestEmailConfirmationRequired
from events.models import Event, Ticket, TicketSaleSource, TicketTier, VenueSeat
from events.models.checkbox import CheckboxAnswer
from events.schema import TicketPurchaseItem
from events.service import checkbox_service, day_member_checkout
from events.service.batch_ticket_service.capacity import CapacityMixin
from events.service.batch_ticket_service.checkout import CheckoutMixin, ResolvedGroup
from events.service.batch_ticket_service.context import (
    CartGroup,
    assert_note_accepted,
    assert_uniform_cart,
    assert_whole_groups,
    validate_cart_shape,
)
from events.service.batch_ticket_service.eligibility import PurchaseEligibilityMixin, assert_event_sells_tickets
from events.service.batch_ticket_service.seats import SeatResolutionMixin
from events.service.discount_code_service import assert_min_purchase_amount
from events.service.event_manager import EventUserEligibility, NextStep, Reasons, UserIsIneligibleError
from events.service.seating.pricing import (
    ZERO,
    build_batch_pricing,
    cart_is_certainly_free,
    should_stamp_price_paid,
)

if t.TYPE_CHECKING:
    from events.schema.ticket import BuyerBillingInfoSchema
    from events.service.attendee_vat_service import BuyerVATContext

logger = structlog.get_logger(__name__)


class BatchTicketService(PurchaseEligibilityMixin, CapacityMixin, SeatResolutionMixin, CheckoutMixin):
    """Service for creating multiple tickets in a single transaction.

    Handles:
    - Cart-shape validation (one group per tier, uniform currency & payment method)
    - Batch size validation against max_tickets_per_user limits
    - Seat resolution (NONE, BEST_AVAILABLE, USER_CHOICE modes)
    - Atomic ticket creation across every tier in the cart
    - Payment flow delegation (online, offline, free)

    The steps live in the sibling mixins (see the package docstring); this class
    owns only the order they run in.
    """

    def _cart_is_certainly_free(self) -> bool:
        """Whether no ticket in this cart can cost anything — see ``pricing.cart_is_certainly_free``.

        Cart-wide: one paid group is enough to need the buyer's VAT context, so this
        is an ``all()`` over the groups, each asked with its own PWYC amount and its
        own applicable code.

        Returns:
            True when every group is certainly free.
        """
        return all(
            cart_is_certainly_free(group.tier, pwyc_amount=group.pwyc_amount, discount_code=self._dc_for(group.tier))
            for group in self.groups
        )

    def _resolve_single_group(self, items: list[TicketPurchaseItem] | None, pwyc_amount: Decimal | None) -> None:
        """Populate ``self.groups`` from whichever constructor form was used.

        The only place ``self.tier`` may be read: it is the single-tier form's marker,
        and this turns that form into the one-group cart the rest of the engine runs on.

        Args:
            items: ``create_batch``'s ``items`` argument — single-tier form only.
            pwyc_amount: ``create_batch``'s ``pwyc_amount`` argument — single-tier form only.

        Raises:
            TypeError: The single-tier form is missing ``items``, or the cart form was given
                ``items``/``pwyc_amount`` (those belong on each group instead).
        """
        if self._single_tier_form:
            if items is None:
                raise TypeError("items is required in the single-tier form")
            self.groups = [
                CartGroup(
                    tier=self.tier,
                    items=items,
                    pwyc_amount=pwyc_amount,
                    price_category_id=self.price_category_id,
                    accessible_required=self.accessible_required,
                )
            ]
        elif items is not None or pwyc_amount is not None:
            raise TypeError("items/pwyc_amount belong to the groups in the cart form")

    def _validate_cart(self) -> None:
        """Reject a malformed cart before anything is locked, priced or written.

        Delegates to :func:`~events.service.batch_ticket_service.context.validate_cart_shape`
        (#846 review fix) — the single authority for cart-shape validation, shared
        with the guest checkout's pre-branch so the two can never drift.

        Raises:
            HttpError: 400 for a duplicated tier, mixed currency, mixed payment method, a
                missing/forbidden/out-of-bounds PWYC amount, or a seat requested twice.
        """
        validate_cart_shape(self.groups)

    @staticmethod
    def _assert_locked_cart_uniformity(locked_tiers: list[TicketTier]) -> None:
        """Re-assert the cart's uniformity invariants on the LOCKED tier rows.

        ``_validate_cart`` proves uniform currency and payment method on the
        *pre-lock* instances the controller loaded, and an organizer write can
        commit between that read and the ``select_for_update`` below (the VIES
        round-trip deliberately sits in that window). Every money decision that
        follows — the branch dispatch, the Payment rows' currency, the Stripe
        line items — is a cart-level read off ONE tier, so it must be proven on
        the locked rows: a sibling flipped from FREE to ONLINE would otherwise
        ride the free path and have its revenue zeroed, and a flipped currency
        would be charged and recorded in the wrong one. Same rules, same
        messages as ``validate_cart_shape`` — this is that check, re-run on the
        rows the writes are made against — delegates to
        :func:`~events.service.batch_ticket_service.context.assert_uniform_cart`,
        the same authority ``validate_cart_shape`` uses, so the two can never drift.

        Args:
            locked_tiers: Each group's locked tier, in cart order.

        Raises:
            HttpError: 400 if the locked rows disagree on currency or payment method.
        """
        assert_uniform_cart(locked_tiers)

    def _price_cart(
        self,
        locked_tiers: list[TicketTier],
        seats_per_group: list[list[VenueSeat | None]],
        *,
        is_comp: bool = False,
    ) -> list[ResolvedGroup]:
        """Price every ticket in every group, and decide per group whether it stamps.

        Single source of truth for PWYC *and* discounts, and the only place that reads a
        tier's category map. Priced off the LOCKED tier, so a concurrent repricing can't
        be undercut by a stale pre-lock read.

        Also the one place ``min_purchase_amount`` is enforced — not in
        ``validate_discount_code``, because only now is the cart's real total known
        (spec §5.6). It is measured over the groups the code actually applies to: a
        threshold met by tiers the code cannot discount would be met by a cart it takes
        nothing off.

        Args:
            locked_tiers: Each group's locked tier, in cart order.
            seats_per_group: Each group's resolved seats, in cart order.
            is_comp: The cart is a complimentary ticket (#1961). Every group stamps its ``price_paid``, so the
                free checkout records 0.00 instead of a NULL that ``tier.price`` would reconstruct as revenue.

        Returns:
            One :class:`ResolvedGroup` per group, in cart order — the group with its
            seats, locked tier, price vector and ``price_paid`` stamp flag.

        Raises:
            HttpError: 400 if the discountable total is below the code's minimum, or if
                a seat is in a category the tier does not price.
        """
        resolved: list[ResolvedGroup] = []
        for group, locked_tier, seats in zip(self.groups, locked_tiers, seats_per_group, strict=True):
            group_code = self._dc_for(locked_tier)
            # stamp: one authority for every writer (spec §5.5), per group. Computed ONCE
            # and handed to every branch that stamps — a branch that recomputes, or
            # silently drops it, is exactly how a category-priced tier ended up with NULL
            # price_paid rows. The ONLINE branch is the sole exception and never reads
            # it — a PERMANENT carve-out (#758): Payment.amount is authoritative there
            # (and is *net* for a reverse-charge buyer). An ONLINE cart the buyer zeroed
            # has no Payment row, so it reroutes to free and does stamp.
            resolved.append(
                ResolvedGroup(
                    group=group,
                    seats=seats,
                    locked_tier=locked_tier,
                    pricing=build_batch_pricing(
                        locked_tier, seats, pwyc_amount=group.pwyc_amount, discount_code=group_code
                    ),
                    stamp=should_stamp_price_paid(
                        locked_tier,
                        pwyc_amount=group.pwyc_amount,
                        has_discount=group_code is not None,
                        is_comp=is_comp,
                    ),
                )
            )

        if self.discount_code is not None:
            discountable_total = sum(
                (rg.pricing.gross_total for rg in resolved if self._dc_for(rg.locked_tier) is not None),
                ZERO,
            )
            assert_min_purchase_amount(self.discount_code, discountable_total)

        return resolved

    def _reroutes_to_free(self, payment_method: str, resolved: list[ResolvedGroup]) -> bool:
        """Does the buyer's own input turn this ONLINE cart into a free one?

        All-or-nothing over the WHOLE cart: a cart mixing 0.00 and positive units stays
        on the paid path so each ticket keeps its 1:1 Payment row (the refund matcher
        relies on that pairing). A zero-priced ONLINE tier with no PWYC/discount input is
        still a misconfiguration, not a free tier — it keeps falling through to the 400
        in ``reserve_batch_payments``. The buyer-input test is cart-level, not per-group:
        a discount scoped to one tier (or one group's PWYC amount) can vouch for a
        DIFFERENT group's 0.00 ONLINE line, letting a misconfigured tier ride a reduced
        cart onto the free path instead of that 400. Tolerated: it needs an organizer to
        have created a 0.00 ONLINE tier (blocked by tier validation) AND every line of
        the cart to be zero.

        Args:
            payment_method: The cart's (uniform, locked) payment method.
            resolved: The cart's resolved groups.

        Returns:
            True when every line of every group is zero because the buyer moved the price.
        """
        if payment_method != TicketTier.PaymentMethod.ONLINE:
            return False
        buyer_reduced_price = self.discount_code is not None or any(
            group.pwyc_amount is not None for group in self.groups
        )
        all_lines = [line for rg in resolved for line in rg.pricing.lines]
        return buyer_reduced_price and bool(all_lines) and all(line.unit_price <= 0 for line in all_lines)

    def _assert_guest_cart_is_paid_online(
        self, payment_method: str, reroutes_to_free: bool, checkbox_answers: list[CheckboxAnswer]
    ) -> None:
        """An unconfirmed guest (#1430) may only reach a genuinely paid ONLINE cart, where Stripe vouches for them.

        Anything else (a zero-total reroute, or a tier flipped to a non-online method since the caller
        checked) needs the emailed link first. So does every cart with ``confirms_first`` (#2118), also when a tier
        changed to ONLINE since the caller checked.

        Args:
            payment_method: The cart's (uniform, locked) payment method.
            reroutes_to_free: Whether the buyer's input zeroed an ONLINE cart.
            checkbox_answers: The checked entries, which the signal carries to the email (#2071).

        Raises:
            GuestEmailConfirmationRequired: The cart is not a paid ONLINE one, or it confirms first.
        """
        if self.unconfirmed_guest and (
            self.confirms_first or reroutes_to_free or payment_method != TicketTier.PaymentMethod.ONLINE
        ):
            raise GuestEmailConfirmationRequired(checkbox_answers)

    def _dispatch_checkout(
        self,
        payment_method: str,
        resolved: list[ResolvedGroup],
        billing_info: "BuyerBillingInfoSchema | None",
        *,
        free: bool,
        comp: bool = False,
    ) -> list[Ticket] | tuple[list[Ticket], UUID]:
        """Run the checkout branch for the cart's payment method.

        Args:
            payment_method: The cart's (uniform, locked) payment method.
            resolved: The cart's resolved groups.
            billing_info: Optional buyer billing info, for the online branch.
            free: The cart takes the free checkout whatever its method: a zeroed ONLINE cart.
            comp: The cart is a complimentary ticket (#1961): the free checkout, stamped
                ``TicketSaleSource.INVITATION_COMP``.

        Returns:
            What the branch returns: ``(tickets, reservation_id)`` online, otherwise the tickets.

        Raises:
            HttpError: 400 for an unknown payment method.
        """
        if comp:
            return self._free_checkout(resolved, sale_source=TicketSaleSource.INVITATION_COMP)
        if free:
            return self._free_checkout(resolved)
        match payment_method:
            case TicketTier.PaymentMethod.ONLINE:
                return self._online_checkout(resolved, billing_info)
            case TicketTier.PaymentMethod.OFFLINE:
                return self._offline_checkout(resolved)
            case TicketTier.PaymentMethod.AT_THE_DOOR:
                return self._at_the_door_checkout(resolved)
            case TicketTier.PaymentMethod.FREE:
                return self._free_checkout(resolved)
            case _:
                raise HttpError(400, str(_("Unknown payment method.")))

    def _assert_event_not_cancelled(self) -> None:
        """Refuse a cancelled event, read under the Event lock that ``assert_per_user_limits`` took.

        Raises:
            UserIsIneligibleError: The same answer as the eligibility gate for an event that is not open.
        """
        if self.event.status != Event.EventStatus.CANCELLED:
            return
        reason = str(_(Reasons.EVENT_IS_NOT_OPEN))
        raise UserIsIneligibleError(
            message=reason,
            eligibility=EventUserEligibility(
                allowed=False,
                event_id=self.event.pk,
                reason=reason,
                reason_code=Reasons.EVENT_IS_NOT_OPEN.code,
                next_step=NextStep.WAIT_FOR_EVENT_TO_OPEN,
            ),
        )

    def _check_checkboxes(self, locked_groups: list[CartGroup]) -> list[CheckboxAnswer]:
        """Check the answers against the boxes of the locked rows (#2071).

        Call it after ``assert_per_user_limits``: that reads ``self.event`` again under its row lock, so an
        organizer edit of the event or of a tier cannot commit between this check and the tickets.

        Args:
            locked_groups: The cart's groups, bound to the locked tiers.

        Returns:
            The entries to store; empty when the cart has no boxes.

        Raises:
            CheckboxError: A required box is not accepted, or an answer does not fit the current boxes.
        """
        event_scope = checkbox_service.CheckboxScope.for_event(self.event)
        return checkbox_service.check_answers(
            [
                checkbox_service.AnsweredList(self.checkbox_answers, [event_scope]),
                *(
                    checkbox_service.AnsweredList(
                        group.checkboxes, [checkbox_service.CheckboxScope.for_tier(group.tier)]
                    )
                    for group in locked_groups
                ),
            ]
        )

    @transaction.atomic
    def create_batch(
        self,
        items: list[TicketPurchaseItem] | None = None,
        pwyc_amount: Decimal | None = None,
        billing_info: "BuyerBillingInfoSchema | None" = None,
        buyer_vat_context: "BuyerVATContext | None" = None,
    ) -> list[Ticket] | tuple[list[Ticket], UUID]:
        """Create a batch of tickets, spanning as many tiers as the cart holds.

        For online payment tiers, reserves the batch (PENDING tickets + PENDING
        Payment rows) and returns the tickets with a reservation_id.
        For free/offline/at-the-door tiers, returns the created tickets.
        A buyer whose invitation waives purchase gets one complimentary ticket on any
        payment method: the free checkout, at 0.00 (see ``purchase_is_waived``, #1961).

        Args:
            items: List of ticket purchase items with guest_name and optional seat_id.
                Single-tier form only — required there, forbidden in the cart form
                (where each :class:`~events.service.batch_ticket_service.context.CartGroup`
                carries its own items).
            pwyc_amount: The buyer's pay-what-you-can amount. **PWYC only** — a
                discount is no longer pre-computed into this parameter by callers;
                pass the validated code as ``discount_code`` to the constructor and
                the pricing service applies it per ticket. Single-tier form only.
            billing_info: Optional buyer billing info for attendee invoicing.
            buyer_vat_context: The buyer's VAT context, when the caller already ran the
                VIES round-trip. Guest checkout pre-resolves it before claiming an
                invitation link, so the token row lock is never held across VIES
                (the same discipline as the tier lock, #632). Resolved here otherwise.

        Returns:
            Either a `(tickets, reservation_id)` tuple for the ONLINE payment
            method, or a list of created Tickets for free/offline/at-the-door.
            Tickets come back in cart order — every group's, concatenated.

        Raises:
            TypeError: If the single-tier form is missing ``items``, or the cart
                form is given ``items``/``pwyc_amount``.
            HttpError: 400 if the event is RSVP-only or does not accept the note; or if validation fails or ticket
                creation fails.
            UserIsIneligibleError: If a tier is gated to membership tiers the buyer
                does not hold.
            CheckboxError: A required checkbox of the event or of a tier is not accepted, or an answer does
                not fit the current boxes (nothing is written). Not raised with ``confirmed_answers``.
            CountryComplianceError: If the cart costs anything and the organizer's
                country blocks paid ticketing.
            GuestEmailConfirmationRequired: ``unconfirmed_guest`` is set and the cart is not a
                paid ONLINE one, or ``confirms_first`` is set (nothing is written).
        """
        self._resolve_single_group(items, pwyc_amount)
        assert_event_sells_tickets(self.event)
        assert_note_accepted(self.event, self.note)

        # Whole-cart shape first: cheapest checks, and the per-tier loops below assume
        # a tier appears once and the cart settles in one currency/method.
        self._validate_cart()

        # Per-tier eligibility: purchasability (invitation-linked restrictions,
        # membership), the membership *tier* the organizer gated this tier to (#807,
        # runs second so the coarser purchasable_by 403 still answers first), and the
        # sale window (#846 — previously never enforced on this path at all).
        for group in self.groups:
            self._assert_purchasable_by(group.tier)
            self._assert_membership_tier_allowed(group.tier)
            self._assert_sale_window(group.tier)

        # Names are enforced here — not in the schema — because only the event knows
        # whether it requires them (#845).
        self.assert_ticket_names(self.groups)

        # The cart settles as one payment, so the method is a cart-level fact —
        # _validate_cart just proved every group agrees on it.
        payment_method = self.groups[0].tier.payment_method
        total_count = sum(len(group.items) for group in self.groups)

        # Resolve the buyer's VAT context (incl. the VIES round-trip) BEFORE
        # locking the tiers, so a contended row is never held across VIES
        # (#632). Price-independent: the arithmetic runs post-lock against each
        # locked tier's fresh price. Only the paid-online path creates Stripe
        # Payment rows; other methods skip it.
        buyer_vat = buyer_vat_context
        if (
            buyer_vat is None
            and not self.confirms_first  # only a check: the click resolves it
            and payment_method == TicketTier.PaymentMethod.ONLINE
            and not self._cart_is_certainly_free()
        ):
            from events.service import stripe_service

            buyer_vat = stripe_service.resolve_attendee_vat_for_reserve(billing_info=billing_info)
        self._reserve_buyer_vat = buyer_vat  # consumed by _online_checkout

        # The buyer's account row first (after VIES, before the tiers): a deletion of the account takes the
        # same lock before it reads the account's tickets, so the two never overlap (#1476).
        lock_account_for_checkout(self.user)

        # Lock every tier in the cart for the capacity checks, in PK order — the
        # deadlock discipline two concurrent carts naming the same tiers in opposite
        # order depend on (same protocol as series_pass_purchase). One query, so the
        # lock set is taken atomically rather than group by group.
        locked = {
            tier.pk: tier
            for tier in TicketTier.objects.select_for_update()
            .filter(pk__in=[group.tier.pk for group in self.groups])
            .order_by("pk")
        }
        locked_tiers = [locked[group.tier.pk] for group in self.groups]
        # Organizer writes can land between the pre-lock read and the lock, so the
        # uniformity _validate_cart proved on the stale instances is re-proven here:
        # every money decision below is a cart-level read off ONE locked tier.
        self._assert_locked_cart_uniformity(locked_tiers)

        # Per-user ticket caps, layered across the whole cart (#846 Decision 4). Runs
        # HERE, under the tier locks (and taking the Event row lock for the event-wide
        # cap), so two concurrent carts by the same buyer are serialized and cannot both
        # read a stale pre-write count and slip past max_tickets_per_user (TOCTOU). The
        # groups are rebound to the LOCKED tier rows so the tier caps are read fresh too —
        # a pre-lock instance could still say None for a cap the organizer just enabled.
        locked_groups = [
            dataclasses.replace(group, tier=locked_tier)
            for group, locked_tier in zip(self.groups, locked_tiers, strict=True)
        ]
        # The group size and the names are re-proven on the locked tier too: a size change can commit between the
        # pre-lock read and the lock (#1770), and the rows below are written in chunks of the locked size.
        assert_whole_groups(locked_groups)
        self.assert_ticket_names(locked_groups)
        # An unconfirmed guest's cart that is not online, or that confirms first (#2118), only gets a check here and
        # goes on to the email. The caller is anonymous, so the answer must not depend on the tickets the address
        # holds; the confirmation counts them.
        only_a_check = self.unconfirmed_guest and (
            self.confirms_first or locked_tiers[0].payment_method != TicketTier.PaymentMethod.ONLINE
        )
        self.assert_per_user_limits(locked_groups, count_held=not only_a_check)
        # Tickets for other people (#2072): on the locked tiers, before any price, discount, payment or write.
        day_member_checkout.assert_cart(
            self.user,
            self.event,
            locked_groups,
            count_held=not only_a_check,
            unconfirmed_guest=self.unconfirmed_guest,
        )
        self._assert_event_not_cancelled()

        # The checkboxes of the event and the tiers, on the locked rows (#2071): before any price, discount or
        # waiver effect, before any ticket, and before an unconfirmed guest is sent to the email.
        # A guest confirmation stores what was checked at the request, and does not check the current boxes.
        confirmed = self.confirmed_answers
        checkbox_answers = self._check_checkboxes(locked_groups) if confirmed is None else confirmed.entries

        # Complimentary ticket (#1961): decided under the locks above, before pricing. The waiver wins over every
        # price input, so the discount code is dropped for this request: nothing is discounted, no minimum is
        # checked, and apply_discount below never consumes a use.
        purchase_waived = self.purchase_is_waived(locked_groups)
        if purchase_waived:
            self.discount_code = None

        # Dispatch off the LOCKED rows, as the single-tier engine always did — the
        # pre-lock read above only decides whether VIES is worth a round-trip.
        locked_payment_method = locked_tiers[0].payment_method

        # One ticket of an invitation waiver ignores the tier and event limits, never a sector's. quantity_sold
        # is still counted, so it can pass total_quantity.
        if not self.capacity_is_waived(locked_groups, count_held=not only_a_check):
            # Check each tier's own capacity against its own group...
            for group, locked_tier in zip(self.groups, locked_tiers, strict=True):
                self.assert_tier_capacity(locked_tier, len(group.items))

            # ...the event's (effective_capacity - soft limit) against the WHOLE cart —
            # per-group would let 2 + 2 through a remaining capacity of 3...
            self.assert_event_capacity(total_count, keep_offer_place=total_count == 1)

        # ...and each sector's (hard limit - cannot be overridden) against the summed
        # demand of every GA group that touches it.
        self.assert_sector_capacities(locked_groups)  # the locked tier's sector gets the ticket

        # Resolve seats for every group in one cross-group pass (single PK-ordered
        # lock over the cart's USER_CHOICE seats — see seats.py).
        seats_per_group = self.resolve_cart_seats(self.groups)

        resolved = self._price_cart(locked_tiers, seats_per_group, is_comp=purchase_waived)

        # Country gate on what the buyer would actually pay (EU layer 1, #1057): catches
        # paid tiers that predate the tier-level gate, on every payment method. A comp pays nothing.
        compliance.assert_sale_allowed(
            self.event.organization,
            locked_payment_method,
            (ZERO if purchase_waived else line.unit_price for rg in resolved for line in rg.pricing.lines),
            [self.event],
        )

        # Log the batch purchase attempt for audit trail
        logger.info(
            "batch_ticket_purchase_started",
            user_id=str(self.user.id),
            event_id=str(self.event.id),
            tier_ids=[str(tier.id) for tier in locked_tiers],
            ticket_count=total_count,
            payment_method=locked_payment_method,
            seat_assignment_modes=[tier.seat_assignment_mode for tier in locked_tiers],
            has_seats=any(seat is not None for seats in seats_per_group for seat in seats),
        )

        # If the buyer's input drives EVERY ticket in EVERY group to zero, an ONLINE
        # cart becomes a free checkout. All-or-nothing over the whole cart: a cart
        # mixing 0.00 and positive units stays on the paid path so each ticket keeps
        # its 1:1 Payment row (the refund matcher relies on that pairing). A
        # zero-priced ONLINE tier with no PWYC/discount input is still a
        # misconfiguration, not a free tier — it keeps falling through to the 400 in
        # reserve_batch_payments.
        #
        # ``ResolvedGroup.stamp`` is carried into the reroute: there is no Payment row here
        # to hold the amount instead, so a group the buyer DID move must record its 0.00 —
        # dropping the flag left ``price_paid`` NULL, the positive claim that ``tier.price``
        # reconstructs the sale, on a ticket that cost 0.00 (spec §5.5). Threaded per group
        # rather than forced True across the cart: the reroute is a cart-level decision, but
        # the flag is a per-tier fact, and a group with no PWYC/discount input on a genuinely
        # 0.00 tier correctly keeps its NULL.
        reroutes_to_free = self._reroutes_to_free(locked_payment_method, resolved)
        if self.confirms_first and locked_payment_method == TicketTier.PaymentMethod.ONLINE and not reroutes_to_free:
            from events.service import stripe_service

            # The reservation asks the same at the click.
            stripe_service.assert_cart_chargeable(
                self.event.organization, [line.unit_price for rg in resolved for line in rg.pricing.lines]
            )
        # Raised HERE: still inside this atomic block, so the seat/lock writes above roll back, and before
        # apply_discount / claim_waitlist_offer_if_any below so an unconfirmed attempt consumes neither.
        self._assert_guest_cart_is_paid_online(locked_payment_method, reroutes_to_free, checkbox_answers)

        # One row of answers per purchase, before the tickets that point at it (#2071).
        self.checkbox_acceptance = checkbox_service.record_acceptance(
            self.user, checkbox_answers, event=self.event, answered_at=confirmed.answered_at if confirmed else None
        )

        # A comp takes the free path on every payment method: ACTIVE, every line 0.00, no Payment row, no Stripe.
        result = self._dispatch_checkout(
            locked_payment_method, resolved, billing_info, free=reroutes_to_free, comp=purchase_waived
        )

        # Cart-level effects, applied once after every group has been written —
        # regardless of which branch above wrote them.
        created_tickets = result[0] if isinstance(result, tuple) else result
        if self.discount_code is not None:
            from events.service import discount_code_service

            # Count the tickets that actually CARRY the code, not the cart. apply_discount
            # both re-checks ``times_used + batch_size > max_uses`` under lock and adds
            # ``batch_size`` to ``times_used``, so charging a scoped code for the groups it
            # doesn't price would burn uses that were never granted — and could refuse a
            # legitimate cart with a 400 on a limit it hasn't actually reached.
            discounted_count = len([ticket for ticket in created_tickets if ticket.discount_code_id is not None])
            discount_code_service.apply_discount(self.discount_code, self.user, discounted_count)
        self.claim_waitlist_offer_if_any()

        return result
