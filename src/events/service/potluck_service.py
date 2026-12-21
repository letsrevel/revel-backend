"""Service functions for potluck management."""

import typing as t
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404

from accounts.models import RevelUser
from events.exceptions import PotluckItemAlreadyClaimedError
from events.models import Event, EventRSVP, PotluckItem, Ticket

logger = structlog.get_logger(__name__)


def create_potluck_item(
    event: Event,
    created_by: RevelUser,
    *,
    assignee: RevelUser | None = None,
    **kwargs: t.Any,
) -> PotluckItem:
    """Create a new potluck item for an event.

    Args:
        event: The event this item belongs to
        created_by: User who created the item
        assignee: Optional user to immediately claim the item (atomic create+claim)
        **kwargs: Additional fields for the potluck item

    Returns:
        The created PotluckItem instance
    """
    return PotluckItem.objects.create(event=event, created_by=created_by, assignee=assignee, **kwargs)


def claim_potluck_item(potluck_item: PotluckItem, user: RevelUser) -> PotluckItem:
    """Claim a potluck item for ``user``.

    The item row is locked first, so of two concurrent claims exactly one wins and the other
    sees the winner's assignee (#1829). Only the item is locked: the entitlement check runs
    before, as plain reads, so this never takes an item lock and then a ticket or RSVP lock
    (the release signals take them in the opposite order).

    Args:
        potluck_item: The item to claim
        user: User claiming the item

    Returns:
        The updated PotluckItem instance

    Raises:
        PotluckItemAlreadyClaimedError: If another user holds the item
    """
    with transaction.atomic():
        # 404, not a 500, when the item was deleted after the caller looked it up.
        locked = get_object_or_404(PotluckItem.objects.select_for_update(), pk=potluck_item.pk)
        if locked.assignee_id is not None and locked.assignee_id != user.id:
            raise PotluckItemAlreadyClaimedError
        locked.assignee = user
        locked.save(update_fields=["assignee"])
    return locked


def unclaim_potluck_item(potluck_item: PotluckItem, user: RevelUser | None = None) -> PotluckItem:
    """Unclaim a potluck item.

    Args:
        potluck_item: The item to unclaim
        user: When given, the item is released only if ``user`` still holds it under the row
            lock; otherwise ``Http404``, like the holder filter in the controller.

    Returns:
        The updated PotluckItem instance
    """
    with transaction.atomic():
        items = PotluckItem.objects.select_for_update()
        if user is not None:
            items = items.filter(assignee=user)
        locked = get_object_or_404(items, pk=potluck_item.pk)
        locked.assignee = None
        locked.save(update_fields=["assignee"])
    return locked


def unclaim_user_potluck_items(event_id: UUID, user_id: UUID) -> int:
    """Unclaim all potluck items for a user at an event.

    This is called when a user's participation status changes (RSVP NO/MAYBE,
    ticket cancelled, or participation deleted).

    Args:
        event_id: The event ID
        user_id: The user ID whose items should be unclaimed

    Returns:
        Number of items that were unclaimed
    """
    # One save per row, not a bulk ``update()``, so the post_save signal sends POTLUCK_ITEM_UNCLAIMED like a
    # manual unclaim (#1828). A user holds a handful of items at one event, so the loop stays small. Locked in
    # pk order; only the rows this user still holds under the lock are written.
    unclaimed_count = 0
    with transaction.atomic():
        locked = PotluckItem.objects.select_for_update().filter(event_id=event_id, assignee_id=user_id).order_by("pk")
        for item in locked:
            item.assignee = None
            item.save(update_fields=["assignee"])
            unclaimed_count += 1

    if unclaimed_count > 0:
        logger.info(
            "potluck_items_unclaimed",
            event_id=str(event_id),
            user_id=str(user_id),
            count=unclaimed_count,
        )

    return unclaimed_count


def user_may_hold_potluck_claims(event_id: UUID, user_id: UUID, *, any_ticket: bool = False) -> bool:
    """Whether the user is entitled to hold potluck claims for the event.

    The single definition shared by the permission (granting) and the signals (releasing):
    an attending ticket (ACTIVE or CHECKED_IN), a YES RSVP, or the organization's owner or
    staff (same semantics as ``Organization.is_owner_or_staff``).

    Args:
        event_id: The event ID.
        user_id: The user ID.
        any_ticket: Accept a ticket of any status (used when releasing an item the user
            already holds, e.g. after a cancellation).
    """
    tickets = Ticket.objects.all() if any_ticket else Ticket.objects.attending()
    return (
        tickets.filter(event_id=event_id, user_id=user_id).exists()
        or EventRSVP.objects.filter(event_id=event_id, user_id=user_id, status=EventRSVP.RsvpStatus.YES).exists()
        or Event.objects.filter(pk=event_id)
        .filter(Q(organization__owner_id=user_id) | Q(organization__staff_members=user_id))
        .exists()
    )


def release_potluck_claims_unless_entitled(event_id: UUID, user_id: UUID) -> None:
    """Unclaim the user's potluck items unless they may still hold claims.

    Cheap when the user holds no claim: one ``EXISTS`` and nothing else, which keeps
    cascade deletes and ordinary saves inexpensive.
    """
    if not PotluckItem.objects.filter(event_id=event_id, assignee_id=user_id).exists():
        return
    if not user_may_hold_potluck_claims(event_id, user_id):
        unclaim_user_potluck_items(event_id, user_id)
