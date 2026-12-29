"""Holder-name (``Ticket.guest_name``) operations.

Split out of ``ticket_service`` rather than added to it: that module sits at 997 of the
1000-line ceiling enforced by ``make file-length``, so it has no room left. Holder-name
rules are cohesive enough to stand alone — see issue #845.
"""

from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from events.models import Ticket, TicketDayMember


def update_guest_name(ticket: Ticket, guest_name: str) -> Ticket:
    """Rename the ticket holder. Owner and organizer surfaces share this rule set.

    Args:
        ticket: The ticket to rename.
        guest_name: The new holder name; empty clears it.

    Returns:
        The saved ticket.

    Raises:
        HttpError: 409 for checked-in/cancelled tickets and tickets for another person; 400 when clearing the
            name on an event that requires names.
    """
    # The person of such a ticket is in ``TicketDayMember`` only (#2072); the buyer changes them there.
    if TicketDayMember.objects.filter(ticket_id=ticket.pk).exists():
        raise HttpError(409, str(_("This ticket is for another person. Change the person instead.")))
    name = guest_name.strip()
    if ticket.status in (Ticket.TicketStatus.CHECKED_IN, Ticket.TicketStatus.CANCELLED):
        raise HttpError(409, str(_("This ticket can no longer be renamed.")))
    if not name:
        # A companion of a group (#1770) follows the tier's flag, as at checkout; a lead or a single ticket
        # follows the event's rule.
        if ticket.is_group_companion:
            if ticket.tier.require_guest_names:
                raise HttpError(400, str(_("This ticket tier requires a name for every person in the group.")))
        elif ticket.event.require_ticket_names:
            raise HttpError(400, str(_("This event requires a name on every ticket.")))
    if name == ticket.guest_name:
        # No-op rename: saving would bump updated_at and needlessly invalidate the
        # cached PDF/pkpass (see the update_fields note below).
        return ticket
    ticket.guest_name = name
    # "updated_at" must be listed explicitly: Django only runs pre_save (and therefore
    # auto_now) for fields named in update_fields. The ticket-file cache key is built from
    # these timestamps (ticket_file_service.compute_content_hash), so omitting it leaves
    # is_cache_valid() True and the stale PDF/pkpass — both of which render guest_name —
    # would be served forever.
    ticket.save(update_fields=["guest_name", "updated_at"])
    return ticket
