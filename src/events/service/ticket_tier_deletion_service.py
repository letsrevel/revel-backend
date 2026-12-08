"""Deleting a ticket tier (#1776): refused while it holds a ticket other than an unfinished checkout."""

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from events.exceptions import TicketTierHasTicketsError
from events.models import Ticket, TicketTier
from events.service.pending_checkout import lock_for_cascade_delete

TIER_HAS_TICKETS_MESSAGE = _("This tier has tickets and cannot be deleted. Pause its sales or hide it instead.")


@transaction.atomic
def delete_ticket_tier(tier: TicketTier) -> None:
    """Delete a ticket tier that has no tickets, or only PENDING ones; those tickets and their payments cascade.

    For the tier's PENDING tickets (unfinished checkouts), the open Stripe Checkout sessions are
    expired after commit and the discount code uses are given back first. The payments and the tier are
    locked first, in the global lock order (``lock_for_cascade_delete``). The ticket check runs after the
    locks, so a payment webhook cannot confirm a PENDING ticket between the check and the delete.

    Raises:
        TicketTierHasTicketsError: The tier has an ACTIVE, CHECKED_IN or CANCELLED ticket. Its payments are
            financial records we keep, so the organizer pauses or hides the tier instead.
    """
    tickets = Ticket.objects.filter(tier=tier)
    lock_for_cascade_delete(tickets, tiers=TicketTier.objects.filter(pk=tier.pk))
    if tickets.exclude(status=Ticket.TicketStatus.PENDING).exists():
        raise TicketTierHasTicketsError(str(TIER_HAS_TICKETS_MESSAGE))
    tier.delete()
