"""The emails about tickets for other people (#2072)."""

from collections.abc import Sequence

from events.models import Ticket, TicketDayMember


def queue_for_tickets(tickets: Sequence[Ticket]) -> None:
    """Queue the email to the person of each ticket that is now ACTIVE and whose person waits for one.

    Call it in the transaction that makes the tickets ACTIVE, or that changes a person. It locks the rows, freezes
    the texts, counts the limits and dispatches after the commit. Tickets without a person are ignored. A row that
    has ``emailed_at`` or ``email_failed_at`` is not queued again.
    """
    raise NotImplementedError


def queue_guest_buyer_link(row: TicketDayMember) -> None:
    """Queue the email with the signed page link to a buyer who has no login. Does nothing for a full account."""
    raise NotImplementedError
