"""Signal handlers for waitlist notifications."""

import functools
import typing as t

import structlog
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from common.utils import on_commit_independent
from events.models import Event, EventRSVP, EventWaitList, Ticket, WaitlistOffer
from events.utils.frontend_urls import frontend_base_url_for
from events.utils.waitlist import able_to_attend
from notifications.enums import NotificationType
from notifications.service.notification_helpers import format_event_datetime, get_event_location_for_user
from notifications.signals import notification_requested

logger = structlog.get_logger(__name__)


def _calculate_attendee_count(event: Event) -> int:
    """Calculate current attendee count for an event.

    This matches the business logic in EventManager._assert_capacity:
    - For ticket events: count ALL non-cancelled tickets (PENDING tickets reserve a spot)
    - For RSVP events: count only YES RSVPs

    Args:
        event: Event to calculate count for

    Returns:
        Current number of attendees (or reserved spots)
    """
    if event.requires_ticket:
        # Count places: every non-cancelled ticket, as capacity does (a group's companions take places, #1770)
        return Ticket.objects.filter(event=event).exclude(status=Ticket.TicketStatus.CANCELLED).count()
    # Count YES RSVPs
    return EventRSVP.objects.filter(event=event, status=EventRSVP.RsvpStatus.YES).count()


def _build_waitlist_spot_context(event: Event, spots_available: int) -> dict[str, t.Any]:
    """Build notification context for WAITLIST_SPOT_AVAILABLE.

    Args:
        event: Event with available spots
        spots_available: Number of spots that became available

    Returns:
        Context dictionary for notification
    """
    frontend_base_url = frontend_base_url_for(event.organization)
    event_start_formatted = format_event_datetime(event.start, event)

    return {
        "event_id": str(event.id),
        "event_name": event.name,
        "event_start": event.start.isoformat() if event.start else "",
        "event_start_formatted": event_start_formatted,
        "event_url": f"{frontend_base_url}/events/{event.id}",
        "organization_id": str(event.organization_id),
        "organization_name": event.organization.name,
        "spots_available": spots_available,
    }


def _notify_waitlist(event: Event, spots_available: int) -> None:
    """Send spot available notifications to the users on the waitlist who can still attend.

    Args:
        event: Event with available spots
        spots_available: Number of spots that became available
    """
    context = _build_waitlist_spot_context(event, spots_available)

    # Get all waitlisted users ordered by join time (FIFO)
    waitlisted_users = (
        able_to_attend(EventWaitList.objects.filter(event=event), event).select_related("user").order_by("created_at")
    )

    for waitlist_entry in waitlisted_users:
        notification_requested.send(
            sender=EventWaitList,
            user=waitlist_entry.user,
            notification_type=NotificationType.WAITLIST_SPOT_AVAILABLE,
            # Location respects each waitlisted user's address visibility
            context={**context, "event_location": get_event_location_for_user(event, waitlist_entry.user)[0]},
        )

    logger.info(
        "waitlist_spot_available_notifications_sent",
        event_id=str(event.id),
        spots_available=spots_available,
        waitlist_count=waitlisted_users.count(),
    )


def _check_and_notify_waitlist(event_id: t.Any, old_count: int) -> None:
    """Check if event went from full to non-full and notify waitlist.

    Args:
        event_id: ID of the event to check
        old_count: Previous attendee count (before the change), with the running offers that the change removed
    """
    event = Event.objects.select_related("organization", "venue").filter(pk=event_id).first()

    # The ticket/RSVP may have been cascaded away by event.delete(): nothing left to notify (#937)
    if event is None:
        return

    # A cancelled or ended event has no place to give, whoever leaves it
    if event.status == Event.EventStatus.CANCELLED or event.end < timezone.now():
        return

    # The lower of the event maximum and the venue capacity, as in the checkout; 0 means no maximum
    capacity = event.effective_capacity
    if capacity == 0:
        return

    # Skip if waitlist is not open
    if not event.waitlist_open:
        return

    # Until the cutoff date Revel offers the place to one person at a time, and that offer has its own notice
    cutoff = event.waitlist_cutoff_date
    if event.waitlist_time_window is not None and (cutoff is None or timezone.now() < cutoff):
        return

    # Calculate current attendee count
    current_count = _calculate_attendee_count(event)

    # A running offer keeps its place, as in the checkout. Offers of the cutoff batch keep none.
    capacity -= WaitlistOffer.objects.filter(
        event=event,
        status=WaitlistOffer.WaitlistOfferStatus.PENDING,
        expires_at__gt=timezone.now(),
        is_cutoff_batch=False,
    ).count()

    # Only notify if we went from full to non-full
    if old_count >= capacity > current_count:
        _notify_waitlist(event, capacity - current_count)


def _takes_place(instance: Ticket | EventRSVP | WaitlistOffer) -> bool:
    """Whether the row takes a place on an event of its kind (see ``_check_and_notify_waitlist``)."""
    if isinstance(instance, WaitlistOffer):
        pending = instance.status == WaitlistOffer.WaitlistOfferStatus.PENDING
        return pending and not instance.is_cutoff_batch and instance.expires_at > timezone.now()
    if isinstance(instance, Ticket):
        return instance.status != Ticket.TicketStatus.CANCELLED
    return instance.status == EventRSVP.RsvpStatus.YES


@receiver(pre_delete, sender=Ticket)
@receiver(pre_delete, sender=EventRSVP)
@receiver(pre_delete, sender=WaitlistOffer)
def collect_places_before_delete(
    sender: type[Ticket] | type[EventRSVP] | type[WaitlistOffer],
    instance: Ticket | EventRSVP | WaitlistOffer,
    origin: t.Any = None,
    **kwargs: t.Any,
) -> None:
    """Note the places that a delete gives back, by event, without a query.

    Django passes the same ``origin`` (a queryset, or an object whose rows cascade) for each row of one delete, and
    sends ``pre_delete`` for all rows before it deletes the first one. So the notes are kept on the origin.
    """
    if _takes_place(instance):
        holder = instance if origin is None else origin  # no truth test: it would run the query of a queryset
        freed = holder.__dict__.setdefault("_waitlist_places_freed", {})
        # Ids, not a number: a delete that is tried again after a rollback notes the same rows again.
        freed.setdefault(sender, {}).setdefault(instance.event_id, set()).add(instance.pk)


@receiver(post_delete, sender=Ticket)
@receiver(post_delete, sender=EventRSVP)
def handle_deletion_waitlist(
    sender: type[Ticket] | type[EventRSVP], instance: Ticket | EventRSVP, origin: t.Any = None, **kwargs: t.Any
) -> None:
    """After commit, notify the waitlist of each full event to which a delete gave back a place.

    The first deleted row of a model handles all events of the delete: all rows of the model are gone by now. One
    query, for any number of rows and events, counts the places still taken. It runs in the transaction of the
    delete, as the count before a status change does. So a delete that commits at the same time does not hide that
    the event was full.
    """
    holder = instance if origin is None else origin
    notes: dict[type, dict[t.Any, set[t.Any]]] = holder.__dict__.get("_waitlist_places_freed", {})
    freed = notes.pop(sender, None)
    if not freed:
        return
    offers = notes.get(WaitlistOffer, {})  # the running offers that the same delete removes, for example with a user
    # A ticket event counts tickets, another event counts "yes" answers: the other kind of row took no place.
    if sender is Ticket:
        taken = Count("tickets", filter=~Q(tickets__status=Ticket.TicketStatus.CANCELLED))
    else:
        taken = Count("rsvps", filter=Q(rsvps__status=EventRSVP.RsvpStatus.YES))
    events = Event.objects.filter(pk__in=freed, waitlist_open=True, requires_ticket=sender is Ticket).order_by()
    for event_id, still_taken in events.annotate(taken=taken).values_list("pk", "taken"):
        old_count = still_taken + len(freed[event_id]) + len(offers.get(event_id, ()))
        on_commit_independent(
            functools.partial(_check_and_notify_waitlist, event_id, old_count),
            "waitlist_check_after_delete_failed",
            event_id=str(event_id),
        )


def remove_user_from_waitlist(event_id: t.Any, user_id: t.Any) -> None:
    """Remove a user from event waitlist.

    Args:
        event_id: ID of the event
        user_id: ID of the user to remove
    """
    deleted_count, _ = EventWaitList.objects.filter(event_id=event_id, user_id=user_id).delete()
    if deleted_count > 0:
        logger.info("user_removed_from_waitlist", event_id=str(event_id), user_id=str(user_id))


# ===== Ticket Signal Handlers =====


@receiver(pre_save, sender=Ticket)
def capture_ticket_count_before_save(sender: type[Ticket], instance: Ticket, **kwargs: t.Any) -> None:
    """Capture attendee count before ticket status change."""
    if instance.pk:
        try:
            old_instance = Ticket.objects.get(pk=instance.pk)
            # Only track if status is changing to/from ACTIVE
            if old_instance.status != instance.status:
                # A group's companions are cancelled (queryset update) before the lead's save: add them back.
                instance._old_attendee_count = _calculate_attendee_count(  # type: ignore[attr-defined]
                    instance.event
                ) + getattr(instance, "_companions_cancelled", 0)
        except Ticket.DoesNotExist:
            logger.debug("ticket_not_found_for_attendee_count", pk=instance.pk)


@receiver(post_save, sender=Ticket)
def handle_ticket_waitlist_logic(sender: type[Ticket], instance: Ticket, created: bool, **kwargs: t.Any) -> None:
    """Handle waitlist logic when ticket is saved.

    Removal timing based on payment method:
    - Online payment: Remove when status becomes ACTIVE (payment completed)
    - Offline: Remove when created as PENDING (spot reserved)
    - Free/At-the-door: Remove when created as ACTIVE (immediate)

    Also notify waitlist if ticket cancellation freed up a spot.
    """
    # Consume the transition once: a later save of the same instance (a refund amount) must not notify again.
    old_count = instance.__dict__.pop("_old_attendee_count", None)
    instance.__dict__.pop("_companions_cancelled", None)

    def process_waitlist() -> None:
        # Remove user from waitlist based on ticket status and payment method
        should_remove = False

        if instance.status == Ticket.TicketStatus.ACTIVE:
            # Always remove for ACTIVE tickets (covers online payment completion, free, and at-the-door tickets)
            should_remove = True
        elif created and instance.status == Ticket.TicketStatus.PENDING:
            # Remove for newly created PENDING tickets with offline payment
            # (Online payment tickets start as PENDING but should only be removed when they become ACTIVE)
            # (AT_THE_DOOR tickets are now created as ACTIVE, so no special handling needed)
            from events.models import TicketTier

            if instance.tier.payment_method == TicketTier.PaymentMethod.OFFLINE:
                should_remove = True

        if should_remove:
            remove_user_from_waitlist(instance.event_id, instance.user_id)

        # Check if we should notify waitlist (when count decreases and event was full)
        if old_count is not None and instance.status == Ticket.TicketStatus.CANCELLED:
            _check_and_notify_waitlist(instance.event_id, old_count)

    # Independent of the other commit callbacks (#1488): a failure is logged and the later ones still run.
    on_commit_independent(
        process_waitlist, "ticket_waitlist_logic_failed", ticket_id=str(instance.pk), event_id=str(instance.event_id)
    )


# ===== RSVP Signal Handlers =====


@receiver(pre_save, sender=EventRSVP)
def capture_rsvp_count_before_save(sender: type[EventRSVP], instance: EventRSVP, **kwargs: t.Any) -> None:
    """Capture attendee count before RSVP status change."""
    if instance.pk:
        try:
            old_instance = EventRSVP.objects.get(pk=instance.pk)
            # Only track if status is changing
            if old_instance.status != instance.status:
                instance._old_rsvp_status = old_instance.status  # type: ignore[attr-defined]
                instance._old_attendee_count = _calculate_attendee_count(instance.event)  # type: ignore[attr-defined]
        except EventRSVP.DoesNotExist:
            logger.debug("rsvp_not_found_for_attendee_count", pk=instance.pk)


@receiver(post_save, sender=EventRSVP)
def handle_rsvp_waitlist_logic(sender: type[EventRSVP], instance: EventRSVP, created: bool, **kwargs: t.Any) -> None:
    """Handle waitlist logic when RSVP is saved.

    - Remove user from waitlist when RSVP is YES or NO (stay on MAYBE)
    - Notify waitlist if RSVP change freed up a spot (YES->NO or YES->MAYBE)
    """

    def process_waitlist() -> None:
        # Remove from waitlist if RSVP is YES or NO (MAYBE users stay on waitlist)
        if instance.status in (EventRSVP.RsvpStatus.YES, EventRSVP.RsvpStatus.NO):
            remove_user_from_waitlist(instance.event_id, instance.user_id)

        # Check if we should notify waitlist (when YES changes to NO/MAYBE and event was full)
        if hasattr(instance, "_old_attendee_count") and hasattr(instance, "_old_rsvp_status"):
            old_status = instance._old_rsvp_status
            # Notify if changed from YES to NO/MAYBE (freed a spot)
            if old_status == EventRSVP.RsvpStatus.YES and instance.status != EventRSVP.RsvpStatus.YES:
                _check_and_notify_waitlist(instance.event_id, instance._old_attendee_count)

    transaction.on_commit(process_waitlist)
