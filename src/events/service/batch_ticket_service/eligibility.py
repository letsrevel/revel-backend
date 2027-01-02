"""May *this buyer* take *this many* tickets from this tier?

The buyer-side half of "no": tier access rules, the sale window, and the
per-user ticket limit. The inventory-side half — is there room at all — lives
in :mod:`.capacity`.
"""

import typing as t
from functools import cached_property
from uuid import UUID

from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from events.models import Event, EventInvitation, OrganizationMember, Ticket, TicketTier
from events.service.batch_ticket_service.context import BatchTicketContext, assert_group_names
from events.service.capacity_waiver import has_capacity_waiver, tier_takes_waiver
from events.service.event_manager import (
    EventUserEligibility,
    NextStep,
    Reasons,
    UserIsIneligibleError,
)
from events.service.tier_eligibility import is_member_excluded
from events.utils.membership_access import get_eligible_membership

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events.service.batch_ticket_service.context import CartGroup


def assert_event_sells_tickets(event: Event) -> None:
    """Assert the event sells tickets at all (RSVP-only events sell nothing).

    Module-level so guest checkout can refuse before it creates a guest account.

    Args:
        event: The event being purchased for.

    Raises:
        HttpError: 400 when ``event.requires_ticket`` is false.
    """
    if not event.requires_ticket:
        raise HttpError(400, str(_("This event is RSVP-only and does not sell tickets.")))


def assert_sale_window(tier: TicketTier) -> None:
    """Assert the tier's sale window is currently open.

    Module-level so paths that gate a tier *before* they build a
    ``BatchTicketService`` can share the exact rule — notably guest checkout,
    which answers a closed window before it creates a guest account.

    Args:
        tier: The tier being purchased from.

    Raises:
        HttpError: 403 when the tier is paused or its sale window is not currently open. No staff
            exemption — matches CanPurchaseTicket, which checked the window before
            any exemption. The pause is reported separately: ``can_purchase()`` covers both, and
            telling a buyer they are "outside of the sale window" while it is wide open is wrong.
    """
    if tier.sales_paused:
        raise HttpError(403, str(_("Ticket sales are paused.")))
    if not tier.can_purchase():
        raise HttpError(403, str(_("You're outside of the sale window.")))


def assert_purchasable_by(
    tier: TicketTier,
    *,
    is_owner_or_staff: bool,
    membership: OrganizationMember | None,
    invitation: EventInvitation | None,
) -> None:
    """Assert a buyer with these standings may purchase from this tier.

    The pure ``purchasable_by`` rule, module-level for the same reason as
    :func:`assert_sale_window`: guest checkout answers it before it validates the
    discount code.

    Args:
        tier: The tier being purchased from.
        is_owner_or_staff: Whether the buyer owns or staffs the organization —
            exempt from every restriction (consistent with CanPurchaseTicket).
        membership: The buyer's eligible (ACTIVE) organization membership, if any.
        invitation: The buyer's invitation to the event, if any. When the tier
            restricts purchase to linked invitations, it must link this tier.

    Raises:
        HttpError: 403 when the buyer does not satisfy the tier's rule.
        UserIsIneligibleError: If the tier is non-members-only and the buyer's membership is
            excluded. Rendered as 400 + the eligibility payload (``members_excluded``).
    """
    PB = TicketTier.PurchasableBy
    if tier.purchasable_by == PB.PUBLIC or is_owner_or_staff:
        return
    is_member = membership is not None

    if tier.purchasable_by == PB.NON_MEMBERS:
        if is_member_excluded(tier, membership):
            raise UserIsIneligibleError(
                message="Not available to members.",
                eligibility=EventUserEligibility(
                    allowed=False,
                    event_id=tier.event_id,
                    reason=str(_(Reasons.MEMBERS_EXCLUDED)),
                    reason_code=Reasons.MEMBERS_EXCLUDED.code,
                    next_step=NextStep.CHOOSE_ANOTHER_TIER,
                ),
            )
        return

    def _invited_passes() -> bool:
        if invitation is None:
            return False
        if tier.restrict_purchase_to_linked_invitations:
            return invitation.tiers.filter(pk=tier.pk).exists()
        return True

    if tier.purchasable_by == PB.MEMBERS and is_member:
        return
    if tier.purchasable_by == PB.INVITED and _invited_passes():
        return
    if tier.purchasable_by == PB.INVITED_AND_MEMBERS and (is_member or _invited_passes()):
        return

    raise HttpError(403, str(_("You are not allowed to purchase from this tier.")))


def assert_membership_tier_allowed(
    tier: TicketTier, event: Event, *, is_owner_or_staff: bool, membership: OrganizationMember | None
) -> None:
    """Assert the buyer holds one of the membership tiers this tier is restricted to.

    Same guard as the membership-tier check in ``tier_eligibility.get_eligible_tiers``,
    applied to the purchase path (#807): the tier listing hid the tier, but nothing
    stopped a direct checkout call. Semantics are copied verbatim — an empty
    restriction is unrestricted, only an ACTIVE membership counts, and the member's
    tier must be one of the required ones (a member with no tier does not qualify).
    Module-level for the same reason as :func:`assert_purchasable_by`.

    Args:
        tier: The tier being purchased from.
        event: The event the tier belongs to (for the eligibility payload).
        is_owner_or_staff: Whether the buyer owns or staffs the organization — exempt.
        membership: The buyer's active membership, if any.

    Raises:
        UserIsIneligibleError: If the buyer does not hold a required membership tier.
            Rendered as 400 + the eligibility payload, so the frontend gets the
            ``membership_tier_required`` reason code instead of an opaque 403.
    """
    required_tier_ids = set(tier.restricted_to_membership_tiers.values_list("id", flat=True))
    if not required_tier_ids:
        return

    if is_owner_or_staff:
        return

    if membership is not None and membership.tier_id in required_tier_ids:
        return

    # UPGRADE_MEMBERSHIP for members and non-members alike: the only way through is
    # to hold one of the named tiers. BECOME_MEMBER would be a dead end — a plain
    # membership request grants no tier, so it would not unblock the purchase.
    raise UserIsIneligibleError(
        message="Membership tier required.",
        eligibility=EventUserEligibility(
            allowed=False,
            event_id=event.id,
            reason=str(_(Reasons.MEMBERSHIP_TIER_REQUIRED)),
            reason_code=Reasons.MEMBERSHIP_TIER_REQUIRED.code,
            next_step=NextStep.UPGRADE_MEMBERSHIP,
        ),
    )


def assert_cart_purchasable_by(event: Event, user: "RevelUser", tiers: t.Iterable[TicketTier]) -> None:
    """Run the per-tier access rules over a cart, resolving the buyer's standings once.

    The same two rules, in the same order, as ``BatchTicketService.create_batch``:
    :func:`assert_purchasable_by` first (so its coarser 403 answers first), then
    :func:`assert_membership_tier_allowed`.

    Args:
        event: The event the cart belongs to.
        user: The buyer.
        tiers: Every tier in the cart.
    """
    is_owner_or_staff = event.organization.is_owner_or_staff(user)
    membership = get_eligible_membership(user, event.organization_id)
    invitation = EventInvitation.objects.filter(event=event, user=user).first()
    for tier in tiers:
        assert_purchasable_by(tier, is_owner_or_staff=is_owner_or_staff, membership=membership, invitation=invitation)
        assert_membership_tier_allowed(tier, event, is_owner_or_staff=is_owner_or_staff, membership=membership)


def _groups_held(ticket_count: int, size: int) -> int:
    """How many groups of ``size`` a buyer's tickets on one tier fill (rounded up; the count itself when size is 1)."""
    return -(-ticket_count // size)


class PurchaseEligibilityMixin(BatchTicketContext):
    """Tier access rules, the sale window, and the per-user ticket limit."""

    # The three lookups below are properties of the buyer, not of any tier, yet the
    # per-tier assertions run once per cart group — cached so a wide cart costs the
    # same queries as a one-group checkout. Instance-scoped, and the service is
    # request-scoped, so there is no staleness to worry about.

    @cached_property
    def _buyer_is_owner_or_staff(self) -> bool:
        return self.event.organization.is_owner_or_staff(self.user)

    @cached_property
    def _buyer_membership(self) -> OrganizationMember | None:
        return get_eligible_membership(self.user, self.event.organization_id)

    @cached_property
    def _buyer_invitation(self) -> EventInvitation | None:
        return EventInvitation.objects.filter(event=self.event, user=self.user).first()

    def _assert_purchasable_by(self, tier: TicketTier) -> None:
        """Assert the user is allowed to purchase from this tier.

        Checks the tier's purchasable_by setting and, when restrict_purchase_to_linked_invitations
        is True, verifies the user's invitation links to this specific tier.

        Staff and org owners are exempt from purchasable_by restrictions (consistent with
        CanPurchaseTicket permission). They can always purchase from any tier on their events.

        Args:
            tier: The tier being purchased from.
        """
        assert_purchasable_by(
            tier,
            is_owner_or_staff=self._buyer_is_owner_or_staff,
            membership=self._buyer_membership,
            invitation=self._buyer_invitation,
        )

    def _assert_membership_tier_allowed(self, tier: TicketTier) -> None:
        """Assert the buyer holds one of the membership tiers this tier is restricted to.

        Same guard as the membership-tier check in ``tier_eligibility.get_eligible_tiers``,
        applied to the purchase path (#807): the tier listing hid the tier, but nothing
        stopped a direct checkout call. Semantics are copied verbatim — an empty
        restriction is unrestricted, only an ACTIVE membership counts, and the member's
        tier must be one of the required ones (a member with no tier does not qualify).

        Staff and org owners are exempt, consistent with ``_assert_purchasable_by``.

        Args:
            tier: The tier being purchased from.

        Raises:
            UserIsIneligibleError: If the buyer does not hold a required membership tier.
                Rendered as 400 + the eligibility payload, so the frontend gets the
                ``membership_tier_required`` reason code instead of an opaque 403.
        """
        assert_membership_tier_allowed(
            tier, self.event, is_owner_or_staff=self._buyer_is_owner_or_staff, membership=self._buyer_membership
        )

    def _assert_sale_window(self, tier: TicketTier) -> None:
        """Delegates to the module-level :func:`assert_sale_window`."""
        assert_sale_window(tier)

    def get_user_ticket_count(self, tier: TicketTier | None = None) -> int:
        """Get count of user's existing non-cancelled tickets.

        Args:
            tier: When given, count only this tier's tickets. When None, count
                across every tier of the event (the event-cap layer).

        Returns:
            Number of held (non-cancelled) tickets the user has.

        The event-cap count is provenance-blind: series-pass-materialized, box-office,
        and waitlist-claimed tickets all consume the buyer's event-wide allowance —
        the literal reading of "maximum tickets per user, across all tiers". A
        series-pass holder on an event with an event cap therefore needs headroom
        (or an uncapped event) to buy add-on tickets.
        """
        qs = Ticket.objects.filter(
            event=self.event,
            user=self.user,
        ).exclude(status=Ticket.TicketStatus.CANCELLED)
        if tier is not None:
            qs = qs.filter(tier=tier)
        return qs.count()

    def get_remaining_tickets(
        self,
        tier: TicketTier,
        *,
        event_capacity_remaining: int | None = None,
        user_tier_count: int | None = None,
        user_event_count: int | None = None,
    ) -> int | None:
        """Get how many more tickets user can purchase for this tier.

        Layered per #846 Decision 4: tier and event per-user caps are independent
        ceilings, both enforced when set — the tier cap no longer falls back to the
        event value, and the event cap counts tickets across every tier.

        Calculates the minimum of:
        1. Tier per-user limit, if the tier sets one.
        2. Event per-user limit (counted across all tiers), if the event sets one.
        3. Event capacity remaining (if provided).

        Note: Tier capacity (total_quantity - quantity_sold) is NOT included here
        because it's checked separately by assert_tier_capacity with proper
        "sold out" error handling (429 status code).

        Args:
            tier: The tier to compute remaining tickets for.
            event_capacity_remaining: Remaining event capacity. None means unlimited
                or not provided. Pass this when you've pre-calculated the event's
                remaining capacity to avoid redundant queries.
            user_tier_count: Pre-computed count of user's tickets for this tier.
                If None, will query the database. Pass this when calling in a loop
                to avoid N+1 queries.
            user_event_count: Pre-computed count of user's tickets across the whole
                event. If None, will query the database when the event sets a cap.

        Returns:
            Number of remaining tickets, or None if all limits are unlimited.
        """
        limits: list[int] = []

        if tier.max_tickets_per_user is not None:
            existing = user_tier_count if user_tier_count is not None else self.get_user_ticket_count(tier)
            # The tier cap counts groups on a group tier (#1770); the result stays in places. N = 1: unchanged.
            size = tier.people_per_ticket
            limits.append(max(0, tier.max_tickets_per_user - _groups_held(existing, size)) * size)

        if self.event.max_tickets_per_user is not None:
            existing = user_event_count if user_event_count is not None else self.get_user_ticket_count()
            limits.append(max(0, self.event.max_tickets_per_user - existing))

        if event_capacity_remaining is not None:
            limits.append(max(0, event_capacity_remaining))

        return min(limits) if limits else None

    def assert_per_user_limits(self, groups: "list[CartGroup]", *, count_held: bool = True) -> None:
        """Assert every per-user ticket cap the cart is subject to.

        Cart-level event-cap check first (one all-tier count against the whole
        cart's total size), then a per-group tier-cap check. Replaces
        ``validate_batch_size`` — see #846 Decision 4 for why the two layers are
        independent rather than one falling back to the other.

        The tier counts come from ONE grouped aggregate over the capped tiers rather
        than a count per group: the per-group call was an N+1 that grew with cart
        width (#846 review fix). ``get_user_ticket_count`` keeps its single-tier form
        for the other callers.

        **Runs under the cart's row locks** (``create_batch`` calls it after the tier
        ``select_for_update``): the tier-cap counts are serialized by the tier lock two
        same-tier carts share, and the event-cap count takes the Event row lock below so
        two carts by the same buyer serialize even when they share no tier. Without those
        locks the count is a pre-write read under READ COMMITTED — both carts read the
        old count, both pass, both write past the cap (TOCTOU). Mirrors
        ``discount_code_service.apply_discount``, which re-checks per-user usage under a
        row lock.

        Args:
            groups: The cart's groups (one per tier).
            count_held: Whether the tickets the buyer already holds count. False checks the cart on its own.

        Raises:
            HttpError: 400 when the event cap or a tier cap is exceeded.
        """
        # Lock the Event row BEFORE reading the cap off it: the pre-lock instance can be
        # stale (an organizer enabling or tightening max_tickets_per_user meanwhile), and a
        # stale None would skip the check entirely. The tier lock only serializes same-tier
        # carts; the event cap spans tiers a concurrent cart need not share, so this anchor
        # (the same one assert_event_capacity takes) is what serializes two carts by the
        # same buyer against the cap.
        self.event = get_object_or_404(Event.objects.select_for_update(), pk=self.event.pk)
        event_cap = self.event.max_tickets_per_user
        if event_cap is not None:
            existing = self.get_user_ticket_count() if count_held else 0
            remaining = max(0, event_cap - existing)
            requested = sum(len(g.items) for g in groups)
            if requested > remaining:
                if remaining == 0:
                    raise HttpError(400, str(_("You have reached the maximum number of tickets for this event.")))
                raise HttpError(
                    400,
                    str(_("You can only purchase {remaining} more ticket(s) for this event.")).format(
                        remaining=remaining
                    ),
                )

        capped_tier_ids = [group.tier.pk for group in groups if group.tier.max_tickets_per_user is not None]
        if not capped_tier_ids:
            return
        tier_counts: dict[UUID, int] = {}
        if count_held:
            tier_counts = {
                row["tier_id"]: row["count"]
                for row in Ticket.objects.filter(
                    event=self.event,
                    user=self.user,
                    tier_id__in=capped_tier_ids,
                )
                .exclude(status=Ticket.TicketStatus.CANCELLED)
                .values("tier_id")
                .annotate(count=Count("id"))
            }

        for group in groups:
            cap = group.tier.max_tickets_per_user
            if cap is None:
                continue
            # The tier cap counts groups on a group tier (#1770); N = 1 gives the plain ticket counts.
            size = group.tier.people_per_ticket
            existing = _groups_held(tier_counts.get(group.tier.pk, 0), size)
            remaining = max(0, cap - existing)
            if len(group.items) // size > remaining:
                if remaining == 0:
                    raise HttpError(400, str(_("You have reached the maximum number of tickets for this tier.")))
                raise HttpError(
                    400,
                    str(_("You can only purchase {remaining} more ticket(s) for this tier.")).format(
                        remaining=remaining * size
                    ),
                )

    def purchase_is_waived(self, groups: "list[CartGroup]") -> bool:
        """Does the buyer's invitation make this cart a complimentary ticket? (#1961).

        An invitation with ``waives_purchase`` gives the invitee ONE free ticket on any tier it may buy from, on
        every payment method. The waiver applies when all of these hold:

        - the cart is not on a FREE tier (it costs nothing already);
        - the buyer's invitation to this event has ``waives_purchase``;
        - the buyer is not a guest (unconfirmed or confirmed guest checkout never gets a comp);
        - at least one ticket of the cart is the buyer's own: the waiver never covers another person (#2072);
        - the buyer holds no non-cancelled ticket on the event: the waiver is one-shot while a ticket is held,
          and a cancelled comp makes it usable again.

        A shareable invitation link that carries ``waives_purchase`` gives a comp to every registered user who
        claims it; its ``max_uses`` is the organizer's control.

        **Runs under the cart's row locks**, after :meth:`assert_per_user_limits` took the Event row lock, so two
        carts by the same buyer cannot both read "no ticket held" and both get a comp.

        Args:
            groups: The cart's groups, bound to the locked tiers.

        Returns:
            True when the cart is checked out as a complimentary ticket.

        Raises:
            HttpError: 400 when the waiver applies and the cart is not exactly one ticket (one group of
                ``people_per_ticket`` items).
        """
        # A FREE cart costs nothing already: the waiver gives nothing, so it neither applies nor refuses
        # a bigger cart. The payment method is uniform across the (locked) cart.
        if groups[0].tier.payment_method == TicketTier.PaymentMethod.FREE:
            return False
        if self.user.guest:
            return False
        if all(item.day_member is not None for group in groups for item in group.items):
            return False
        # A fresh read, not the cached ``_buyer_invitation`` loaded before the locks: an organizer who revokes the
        # waiver meanwhile must win. No row lock: the organizer's invitation update (``tiers.set``) takes KEY SHARE
        # on the tier rows this checkout holds FOR UPDATE, so locking the invitation here could deadlock.
        if not EventInvitation.objects.filter(event=self.event, user=self.user, waives_purchase=True).exists():
            return False
        if self.get_user_ticket_count() > 0:
            return False
        if len(groups) != 1 or len(groups[0].items) != groups[0].tier.people_per_ticket:
            raise HttpError(
                400,
                str(_("A complimentary invitation covers one ticket. Check out your own ticket on its own first.")),
            )
        return True

    def capacity_is_waived(self, groups: "list[CartGroup]", *, count_held: bool = True) -> bool:
        """Whether this cart is the one ticket that ignores the event maximum and the tier quantity.

        A ticket for another person never does (#2072).

        The rules are in ``events.service.capacity_waiver``. The capacity of a sector still counts.

        **Runs under the cart's row locks**, after :meth:`assert_per_user_limits` took the Event row lock, so two
        carts by the same buyer cannot both read "no ticket held". The invitation is read without a row lock,
        for the reason given in :meth:`purchase_is_waived`.

        Args:
            groups: The cart's groups, bound to the locked tiers.
            count_held: Whether a held ticket takes the waiver away. False checks the cart on its own.

        Returns:
            True when the event and tier capacity checks do not apply.
        """
        if len(groups) != 1 or len(groups[0].items) != 1 or not tier_takes_waiver(groups[0].tier):
            return False
        if groups[0].items[0].day_member is not None:
            return False
        if not self.personal_capacity_waiver or not has_capacity_waiver(self.event, self.user):
            return False
        return not (count_held and self.get_user_ticket_count() > 0)

    def assert_ticket_names(self, groups: "list[CartGroup]") -> None:
        """Enforce the holder-name rules: ``Event.require_ticket_names`` and ``TicketTier.require_guest_names``.

        Runs for buyer-facing paths only; box office stays exempt — it defaults the
        name itself. This is the authoritative gate for every path that reaches
        create_batch. ``handle_guest_ticket_checkout`` also enforces the rule before it
        creates a guest account. Both call
        :func:`~events.service.batch_ticket_service.context.assert_group_names`.

        Args:
            groups: The cart's groups.

        Raises:
            HttpError: 400 when a required name is missing.
        """
        assert_group_names(self.event, groups)
