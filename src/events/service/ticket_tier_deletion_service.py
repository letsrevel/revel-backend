"""Deleting a ticket tier (#1776): refused while it holds a ticket other than an unfinished checkout."""

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from events.exceptions import TicketTierHasTicketsError
from events.models import Ticket, TicketTier
from events.service import checkbox_cleanup
from events.service.discount_code_service import codes_scoped_to, deactivate_codes_orphaned_by_delete
from events.service.held_pass_dates import store_ends_of_removed_tickets_after_commit
from events.service.pending_checkout import lock_for_cascade_delete

TIER_HAS_TICKETS_MESSAGE = _("This tier has tickets and cannot be deleted. Pause its sales or hide it instead.")


@transaction.atomic
def delete_ticket_tier(tier: TicketTier) -> None:
    """Delete a ticket tier that has no tickets, or only PENDING ones; those tickets and their payments cascade.

    For the tier's PENDING tickets (unfinished checkouts), the open Stripe Checkout sessions are
    expired after commit and the discount code uses are given back first. The payments and the tier are
    locked first, in the global lock order (``lock_for_cascade_delete``), then every ticket of the tier. The
    statuses are read under those locks, so no PENDING ticket can be confirmed between the check and the delete.

    Raises:
        TicketTierHasTicketsError: The tier has an ACTIVE, CHECKED_IN or CANCELLED ticket. Its payments are
            financial records we keep, so the organizer pauses or hides the tier instead.
    """
    tickets = Ticket.objects.filter(tier=tier)
    # lock_tickets: a ticket with no Payment row (an offline series pass) could otherwise become ACTIVE meanwhile.
    tiers = TicketTier.objects.filter(pk=tier.pk)
    code_ids = lock_for_cascade_delete(tickets, tiers=tiers, lock_tickets=True, codes=codes_scoped_to(tiers=tiers))
    statuses = set(tickets.values_list("status", flat=True))
    if statuses - {Ticket.TicketStatus.PENDING}:
        raise TicketTierHasTicketsError(str(TIER_HAS_TICKETS_MESSAGE))
    deactivate_codes_orphaned_by_delete(code_ids, tiers=tiers)
    answer_ids = checkbox_cleanup.acceptance_ids(tickets)  # all PENDING here: unfinished checkouts (#2071)
    store_ends_of_removed_tickets_after_commit(tickets)  # an unpaid pass ticket can have no tier link (#2100)
    tier.delete()
    checkbox_cleanup.delete_orphaned_acceptances(answer_ids)
