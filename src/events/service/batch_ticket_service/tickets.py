"""Writing the ticket rows — ``bulk_create`` and the side effects it skips.

Everything that touches the ``Ticket`` table for a batch lives here: stamping the
money columns from the price vector, claiming a waitlist offer, and firing the
post_save side effects ``bulk_create`` does not.
"""

import copy

from common.utils import on_commit_independent
from events.models import Ticket, TicketSaleSource, TicketTier, VenueSeat
from events.models.discount_code import DiscountCode
from events.schema import TicketPurchaseItem
from events.service import (
    checkbox_service,
    day_member_rules,
    day_member_service,
    day_membership_service,
    ticket_number_service,
)
from events.service.batch_ticket_service.context import BatchTicketContext
from events.service.seating.pricing import TicketPrice
from events.tasks import build_attendee_visibility_flags
from notifications.signals.ticket import send_batch_ticket_created_notifications
from notifications.signals.waitlist import remove_user_from_waitlist


class TicketWriterMixin(BatchTicketContext):
    """Create the batch's ``Ticket`` rows and run what ``bulk_create`` skips."""

    def create_tickets(
        self,
        items: list[TicketPurchaseItem],
        seats: list[VenueSeat | None],
        status: Ticket.TicketStatus,
        lines: list[TicketPrice],
        *,
        tier: TicketTier,
        discount_code: DiscountCode | None,
        stamp_price_paid: bool = False,
        sale_source: TicketSaleSource = TicketSaleSource.CHECKOUT,
    ) -> list[Ticket]:
        """Create ticket objects with the specified status.

        Pure row construction: builds, cleans and ``bulk_create``s the tickets for
        one group and returns them. Does **not** apply discount usage or claim a
        waitlist offer — those are cart-level effects the caller (``create_batch``)
        applies once, after every group in the cart has been written.

        ``price_paid`` and ``discount_amount`` are stamped **per ticket** from the
        price vector; on a mixed cart both legitimately differ row to row.
        ``discount_amount`` stays NULL when there is no discount code — the vector
        carries ``0.00`` there, but the column's "no code was applied" meaning is
        what the revenue detail sheet reads.

        On a group tier (``people_per_ticket`` > 1, #1770) the items are chunked in order;
        every row of a chunk gets ``group_id`` = the lead's id, and only the lead carries the
        discount code. N = 1 leaves ``group_id`` NULL.

        Args:
            items: List of ticket purchase items.
            seats: List of seats (or None) corresponding to items.
            status: The status to set on created tickets.
            lines: Per-ticket prices, positionally aligned with ``items``.
            tier: The tier this group of tickets belongs to (a cart can span
                several tiers — Task 7 passes each group's own locked tier).
            discount_code: The code applicable to this group, or ``None`` when the
                cart's code doesn't apply to it (a cart's code applies only to some
                groups).
            stamp_price_paid: Whether to write the unit price to ``price_paid``. Never
                decided here — ask ``pricing.should_stamp_price_paid`` (spec §5.5).
            sale_source: How the tickets were issued (#1013); the box office overrides it.

        Returns:
            List of created Ticket objects.
        """
        default_name = self._default_guest_name()
        # The purchase's one row of checkbox answers (#2071), if it says anything about a ticket of this tier.
        acceptance = self.checkbox_acceptance
        if acceptance and not checkbox_service.answers_for_ticket(acceptance.answers, self.event.pk, tier.pk):
            acceptance = None

        pronouns = self.guest_pronouns if self.guest_pronouns and self.guest_pronouns.tier_id == tier.pk else None
        size = tier.people_per_ticket
        tickets: list[Ticket] = []
        lead: Ticket | None = None
        for index, (item, seat, line) in enumerate(zip(items, seats, lines, strict=True)):
            # Group tier (#1770): items come in chunks of ``size``; the first of a chunk is the lead. It keeps
            # today's name default and carries the discount code. Companions never inherit the buyer's name.
            is_lead = index % size == 0
            ticket = Ticket(
                event=self.event,
                tier=tier,
                user=self.user,
                status=status,
                # A ticket for another person has no holder name: their name is in ``TicketDayMember`` only (#2072).
                guest_name=""
                if item.day_member
                else (item.guest_name or default_name)
                if is_lead
                else (item.guest_name or ""),
                price_paid=line.unit_price if stamp_price_paid else None,
                discount_code=discount_code if is_lead else None,
                discount_amount=line.discount_amount if discount_code is not None and is_lead else None,
                # Deep-copy the JSON snapshot so the ticket row doesn't share a dict
                # reference with the live tier. Protects the "immutable snapshot"
                # contract against future in-place mutation of tier.refund_policy.
                refund_policy_snapshot=(copy.deepcopy(tier.refund_policy) if tier.refund_policy else None),
                attribution=self.attribution,
                sale_source=sale_source,
                unconfirmed_guest=self.unconfirmed_guest,
                checkbox_acceptance=acceptance,
                note=self.note,
                # ``is_lead`` again: the group size can change between the emailed link and the click.
                guest_pronouns=pronouns.text if pronouns and is_lead and pronouns.position == index else "",
            )
            if size > 1:
                if is_lead:
                    lead = ticket
                ticket.group_id = lead.id if lead is not None else None
            if seat:
                ticket.seat = seat
                ticket.sector = seat.sector
                ticket.venue = seat.sector.venue
            elif tier.venue:
                ticket.venue = tier.venue
                if tier.sector:
                    ticket.sector = tier.sector

            # Skip FK validation - we've already validated event, tier, user exist
            # full_clean() would query DB to check each FK exists (3+ queries per ticket)
            ticket.clean_fields(
                exclude=[
                    "event",
                    "tier",
                    "user",
                    "seat",
                    "sector",
                    "venue",
                    "discount_code",
                    "refund_policy_snapshot",
                    "checkbox_acceptance",
                ]
            )
            ticket.clean()
            tickets.append(ticket)

        created = Ticket.objects.bulk_create(tickets)
        # Before the grant: a ticket with a person row gives the buyer no membership (#2072).
        for ticket, item in zip(created, items, strict=True):
            if item.day_member is not None:
                person = day_member_rules.clean_person(item.day_member.full_name, item.day_member.email)
                day_member_service.add_person(ticket, *person)
        # bulk_create skips post_save, so number the tickets issued right away (free / reroute).
        # Lock order: ... Ticket -> MembershipRecord -> TicketNumberSequence, so grant before numbering.
        day_membership_service.on_tickets_issued(created)  # ...and the day-membership grant (ACTIVE only)
        ticket_number_service.assign_ticket_numbers(created)
        return created

    def _default_guest_name(self) -> str:
        """Holder-name fallback when the buyer omitted one (flag off).

        Never derives from the email: get_display_name() bottoms out at
        username — which registration sets to the email for every account,
        not just guests — so stop at the name fields and fall back to blank.

        Returns:
            The buyer's preferred or real name, or a blank string.
        """
        return self.user.preferred_name or self.user.get_full_name()

    def claim_waitlist_offer_if_any(self) -> None:
        """Mark a pending unexpired WaitlistOffer for this (event, user) as CLAIMED.

        Mirrors EventManager._claim_active_offer for ticket purchase flows.
        Fires on PENDING-ticket creation (online checkout) as well as active
        ticket creation (free/offline/at-the-door) because the PENDING ticket
        already counts toward capacity — without claiming the offer here the
        user would consume two capacity slots. No-op when the user has no
        pending offer.

        Public (no leading underscore) because it is a deliberate cross-module API:
        ``create_batch`` calls it once per cart, and ``seating.box_office.sell``
        calls it directly for door sales, which bypass ``create_batch`` entirely.
        """
        from django.utils import timezone

        from events.models import EventWaitList, WaitlistOffer

        now = timezone.now()
        offer = (
            WaitlistOffer.objects.select_for_update()
            .filter(
                event=self.event,
                user=self.user,
                status=WaitlistOffer.WaitlistOfferStatus.PENDING,
                expires_at__gt=now,
            )
            .first()
        )
        if offer is None:
            return
        offer.status = WaitlistOffer.WaitlistOfferStatus.CLAIMED
        offer.claimed_at = now
        offer.save(update_fields=["status", "claimed_at"])
        EventWaitList.objects.filter(event=self.event, user=self.user).delete()
        # Defensive nudge — see EventManager._claim_active_offer for rationale.
        from events.service.waitlist_service import enqueue_waitlist_processing

        enqueue_waitlist_processing(self.event.id)

    def trigger_bulk_create_side_effects(self, tickets: list[Ticket], *, free: bool = False) -> None:
        """Trigger side effects that post_save signals would normally handle.

        Django's bulk_create does NOT trigger post_save signals, so we must
        manually trigger the necessary side effects:
        - Update attendee_count via build_attendee_visibility_flags task
        - Send ticket created notifications
        - Remove user from waitlist

        Each step has its own commit callback, as with the per-ticket receivers: a failed step
        is logged with its ids, and the other steps and the later callbacks still run (#1488).

        Args:
            tickets: List of tickets created via bulk_create.
            free: The tickets came from the free checkout; see ``send_batch_ticket_created_notifications``.
        """
        event_id, user_id = self.event.id, self.user.id
        ids = {"event_id": str(event_id), "user_id": str(user_id)}
        # Update attendee_count (once per batch, not per ticket)
        on_commit_independent(
            lambda: build_attendee_visibility_flags.delay(str(event_id)), "visibility_flags_dispatch_failed", **ids
        )
        # Send notifications for all tickets in batch (fetches shared data once)
        on_commit_independent(
            lambda: send_batch_ticket_created_notifications(tickets, free=free),
            "batch_ticket_notifications_failed",
            **ids,
        )
        # Remove user from waitlist (once per batch)
        on_commit_independent(
            lambda: remove_user_from_waitlist(event_id, user_id), "batch_ticket_waitlist_removal_failed", **ids
        )
