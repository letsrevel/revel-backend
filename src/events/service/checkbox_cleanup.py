"""Delete the checkbox answers of abandoned checkouts, with their PENDING tickets (#2071).

Use ``delete_abandoned_tickets``. A caller that deletes the tickets in another way calls ``acceptance_ids``
before the delete and ``delete_orphaned_acceptances`` after it, in the same transaction. Neither takes a lock
before the ticket delete, so the lock order of the caller stays.
"""

import typing as t
from uuid import UUID

from django.db.models import Q, QuerySet

from events.models import CheckboxAcceptance, HeldSeriesPass, Ticket


def acceptance_ids(tickets: QuerySet[Ticket]) -> set[UUID]:
    """The answer rows that the tickets point at, and those of their series passes.

    The pass counts too: when the tickets that point at its answers were deleted earlier, only the pass leads
    to them. One query, and one more when there are pass tickets.
    """
    rows = tickets.filter(Q(checkbox_acceptance__isnull=False) | Q(held_pass__isnull=False)).values_list(
        "checkbox_acceptance_id", "held_pass_id"
    )
    ids: set[UUID] = set()
    pass_ids: set[UUID] = set()
    for answer_id, pass_id in rows:
        if answer_id:
            ids.add(answer_id)
        if pass_id:
            pass_ids.add(pass_id)
    if pass_ids:
        ids.update(CheckboxAcceptance.objects.filter(held_pass__in=pass_ids).values_list("pk", flat=True))
    return ids


def delete_abandoned_tickets(tickets: QuerySet[Ticket]) -> None:
    """Delete the PENDING tickets of abandoned checkouts, and their answers.

    Args:
        tickets: The tickets to delete, under the locks of the caller.
    """
    answer_ids = acceptance_ids(tickets)
    tickets.delete()
    delete_orphaned_acceptances(answer_ids)


def delete_orphaned_acceptances(ids: t.Collection[UUID | None]) -> None:
    """Delete the rows of ``ids`` that nothing points at any more.

    A row stays while a ticket points at it, and when it belongs to an RSVP. A row of a held series pass goes
    only when no ticket points at it and the pass is CANCELLED: an abandoned checkout, whose expiry route
    cancels the pass before it deletes the PENDING tickets.

    Args:
        ids: The candidates; None values are ignored. No query when nothing is left.
    """
    # ponytail: two transactions that delete different tickets of one purchase at the same time both see the
    # other's ticket and keep the row. A sweep of rows with no owner is the upgrade path.
    if wanted := {pk for pk in ids if pk is not None}:
        CheckboxAcceptance.objects.filter(
            Q(held_pass__isnull=True) | Q(held_pass__status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED),
            pk__in=wanted,
            tickets__isnull=True,
            rsvp__isnull=True,
        ).delete()
