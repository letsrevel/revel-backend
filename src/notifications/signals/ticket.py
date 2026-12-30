"""Signal handlers for ticket notifications."""

import typing as t

import structlog
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from accounts.models import RevelUser
from common.utils import on_commit_independent
from events.models import Event, Ticket, TicketTier
from events.service.holder_visibility import is_known_holder
from events.utils.erased_holder import holder_email
from events.utils.frontend_urls import frontend_base_url_for
from notifications.enums import NotificationType
from notifications.service.eligibility import get_staff_for_notification
from notifications.service.notification_helpers import (
    format_event_datetime,
    get_event_location_for_user,
    notify_org_staff,
)
from notifications.signals import notification_requested

logger = structlog.get_logger(__name__)


def _get_ticket_action_for_payment_method(payment_method: str) -> str | None:
    """Get action string for ticket creation based on payment method.

    Args:
        payment_method: Payment method from TicketTier.PaymentMethod

    Returns:
        Action string for notification, or None for online payments
    """
    action_map: dict[str, str] = {
        TicketTier.PaymentMethod.FREE: "free_ticket_created",
        TicketTier.PaymentMethod.OFFLINE: "offline_payment_pending",
        TicketTier.PaymentMethod.AT_THE_DOOR: "at_door_ticket_created",
    }
    return action_map.get(payment_method)


def staff_holder_name(ticket: Ticket, *, known: bool | None = None) -> str:
    """Name a staff notification shows for the ticket holder.

    A holder known to the organization through their own acts is shown by their account name. For any
    other holder, staff see only what staff supplied: the ticket's ``guest_name``, else the email.

    Args:
        ticket: The ticket (``event.organization`` and ``user`` are read).
        known: Precomputed ``is_known_holder`` result, to avoid a query per ticket in a batch.
    """
    if ticket.user.erased_at:  # only the holder snapshot on the ticket is left
        return ticket.guest_name or ticket.holder_email
    if known is None:
        known = is_known_holder(ticket.event.organization, ticket.user)
    return ticket.user.get_display_name() if known else (ticket.guest_name or ticket.user.email)


def _staff_location_context(event: Event) -> dict[str, t.Any]:
    """Unrestricted location fields for staff/owner contexts (staff always see the address)."""
    context: dict[str, t.Any] = {"event_location": event.full_address()}
    if event.location_maps_url:
        context["address_url"] = event.location_maps_url
    return context


def _build_base_event_context(event: Event, user: RevelUser | None) -> dict[str, t.Any]:
    """Build common event context fields used across notifications.

    The location respects the recipient's address visibility.

    Args:
        event: Event to build context for
        user: The recipient (ticket holder), or ``None`` for a staff context, which always
            gets the unrestricted location.

    Returns:
        Dictionary with event_id, event_name, event_location, event_url, event_start_formatted,
        organization_id, organization_name, and optionally address_url
    """
    if user is None:
        staff_location = _staff_location_context(event)
        event_location, address_url = staff_location["event_location"], staff_location.get("address_url", "")
    else:
        event_location, address_url = get_event_location_for_user(event, user)
    frontend_base_url = frontend_base_url_for(event.organization)
    frontend_url = f"{frontend_base_url}/events/{event.id}"

    event_start_formatted = format_event_datetime(event.start, event)

    context: dict[str, t.Any] = {
        "event_id": str(event.id),
        "event_name": event.name,
        "event_location": event_location,
        "event_url": frontend_url,
        "event_start_formatted": event_start_formatted,
        "organization_id": str(event.organization_id),
        "organization_name": event.organization.name,
    }

    if address_url:
        context["address_url"] = address_url

    return context


def group_context(ticket: Ticket) -> dict[str, t.Any]:
    """Group fields for the purchase notifications of a group ticket's lead (#1770).

    Empty for a single ticket, so a one-person purchase renders as it always did.

    Args:
        ticket: The lead ticket of the purchase (``group_id`` equals its id).

    Returns:
        ``group_size`` (people the purchase admits) and ``group_member_names`` (the names given
        for the other people, possibly empty), or ``{}``.
    """
    size = ticket.tier.people_per_ticket
    if size <= 1 or ticket.group_id is None:
        return {}
    names = (
        Ticket.objects.filter(group_id=ticket.group_id)
        .exclude(pk=ticket.pk)
        .exclude(guest_name="")
        .order_by("created_at", "pk")
        .values_list("guest_name", flat=True)
    )
    # One line per name: a newline in a name must not start a new row in the Markdown or text templates.
    return {"group_size": size, "group_member_names": [" ".join(name.split()) for name in names]}


def _staff_note_context(ticket: Ticket) -> dict[str, str]:
    """The buyer's note for the one staff notification of a purchase that carries it (#2116).

    Args:
        ticket: The ticket whose staff notification carries the note.

    Returns:
        ``ticket_note`` on one line, or ``{}`` when there is no note.
    """
    # One line: a newline in the note must not start a new row in the Markdown or text templates.
    note = " ".join(ticket.note.split())
    return {"ticket_note": note} if note else {}


def _build_ticket_created_context(ticket: Ticket, *, for_staff: bool = False) -> dict[str, t.Any]:
    """Build notification context for TICKET_CREATED (unrestricted location when ``for_staff``)."""
    event = ticket.event
    base_context = _build_base_event_context(event, None if for_staff else ticket.user)

    # Get manual payment instructions if available
    manual_payment_instructions = None
    if ticket.tier.manual_payment_instructions:
        manual_payment_instructions = ticket.tier.manual_payment_instructions

    return {
        **base_context,
        "ticket_id": str(ticket.id),
        "ticket_reference": str(ticket.id),
        "event_start": event.start.isoformat() if event.start else "",
        "tier_name": ticket.tier.name,
        "tier_price": str(ticket.tier.price),
        "ticket_status": ticket.status,
        "quantity": 1,  # Single ticket per notification
        "total_price": str(ticket.tier.price),
        "frontend_url": base_context["event_url"],  # Alias for backwards compatibility
        "payment_method": ticket.tier.payment_method,
        "manual_payment_instructions": manual_payment_instructions,
        **group_context(ticket),
    }


def _build_ticket_updated_context(ticket: Ticket, old_status: str) -> dict[str, t.Any]:
    """Build notification context for TICKET_UPDATED."""
    event = ticket.event
    base_context = _build_base_event_context(event, ticket.user)

    # Determine action based on status change
    action = "updated"
    if old_status == Ticket.TicketStatus.PENDING and ticket.status == Ticket.TicketStatus.ACTIVE:
        action = "activated"
    elif ticket.status == Ticket.TicketStatus.CANCELLED:
        action = "cancelled"
    elif ticket.status == Ticket.TicketStatus.CHECKED_IN:
        action = "checked in"

    # Surface the refund amount (set transiently on the instance by the cancellation
    # service / Stripe webhook handler) so the TICKET_CANCELLED template can report
    # it in the same notification that announces the cancellation. Without this the
    # user would only learn the refund amount later, via the TICKET_REFUNDED
    # notification fired by the Payment signal when the webhook flips the Payment.
    refund_amount_hint = getattr(ticket, "_refund_amount", "") or ""
    refund_currency_hint = getattr(ticket, "_refund_currency", "") or ""

    return {
        **base_context,
        "ticket_id": str(ticket.id),
        "ticket_reference": str(ticket.id),
        "tier_name": ticket.tier.name,
        "ticket_status": ticket.status,
        "old_status": old_status,
        "new_status": ticket.status,
        "action": action,
        "cancellation_source": ticket.cancellation_source or "",
        "cancellation_reason": ticket.cancellation_reason or "",
        "refund_amount": refund_amount_hint,
        "payment_currency": refund_currency_hint,
        # The "activated" email is the lead's confirmation for the whole group (#1770).
        **(group_context(ticket) if action == "activated" else {}),
    }


def _send_ticket_created_notifications(ticket: Ticket) -> None:
    """Send notifications for newly created ticket.

    Notifies both the ticket holder and organization staff/owners.
    Only sends notifications for offline/free tiers (online payment handled by payment service).

    Args:
        ticket: The newly created ticket
    """
    action = _get_ticket_action_for_payment_method(ticket.tier.payment_method)
    if not action:
        return  # Online payment - handled by payment service
    if ticket.is_group_companion:
        return  # One purchase email per group, sent for the lead (#1770)

    base_context = _build_ticket_created_context(ticket)
    context = base_context
    if ticket.status == Ticket.TicketStatus.PENDING:
        # A pending-payment email carries no attachments — the PDF/pkpass QR
        # would look like a valid pass before payment. Everything arrives with
        # the activation email; until then the webapp is the only source.
        context = {**context, "include_pdf": False, "include_ics": False, "include_pkpass": False}

    # Notify ticket holder
    notification_requested.send(
        sender=Ticket,
        user=ticket.user,
        notification_type=NotificationType.TICKET_CREATED,
        context=context,
    )

    # Notify staff/owners with additional context (staff templates attach nothing)
    staff_context = {
        **base_context,
        **_staff_location_context(ticket.event),
        "ticket_holder_name": staff_holder_name(ticket),
        "ticket_holder_email": holder_email(ticket),
    }
    notify_org_staff(
        organization_id=ticket.event.organization_id,
        event_id=ticket.event_id,
        notification_type=NotificationType.STAFF_TICKET_CREATED,
        context=staff_context,
        sender=Ticket,
    )


def send_batch_ticket_created_notifications(tickets: list[Ticket], *, free: bool = False) -> None:
    """Send notifications for a batch of newly created tickets.

    Optimized version of _send_ticket_created_notifications for bulk_create scenarios.
    Fetches shared data (SiteSettings, staff) once instead of per-ticket.

    Args:
        tickets: List of tickets created in the same batch (same event and user; a
            multi-tier cart (#846) means tiers MAY differ per ticket, so every
            tier-derived value is read from ``ticket.tier`` inside the loop — only
            the genuinely cart-wide data (SiteSettings, staff, event, and the
            payment method, which ``validate_cart_shape`` keeps uniform) is hoisted)
        free: The tickets came from the free checkout whatever the tier's payment method: a
            complimentary ticket (#1961) or a zeroed ONLINE cart. They get the free-ticket
            notification, not the online (none: no Payment ever confirms them), offline or
            at-the-door one.
    """
    # Local import: ``events.service.batch_ticket_service.tickets`` imports this module
    # at module level, so the events service layer is only reachable from inside the
    # function body (same pattern as ``notifications.service.templates.ticket_templates``).
    from events.service.seating.pricing import recorded_or_resolved_price

    if not tickets:
        return

    first_ticket = tickets[0]
    action = "free_ticket_created" if free else _get_ticket_action_for_payment_method(first_ticket.tier.payment_method)
    if not action:
        return  # Online payment - handled by payment service

    # Fetch shared data ONCE for all tickets
    event = first_ticket.event
    frontend_base_url = frontend_base_url_for(event.organization)
    frontend_url = f"{frontend_base_url}/events/{event.id}"

    event_start_formatted = format_event_datetime(event.start, event)

    # Build base context once
    base_context: dict[str, t.Any] = {
        "event_id": str(event.id),
        "event_name": event.name,
        "event_url": frontend_url,
        "event_start_formatted": event_start_formatted,
        "organization_id": str(event.organization_id),
        "organization_name": event.organization.name,
        "event_start": event.start.isoformat() if event.start else "",
        # Uniform across the cart by construction (validate_cart_shape rejects a
        # mixed-payment-method cart); every other tier-derived value is per-ticket.
        "payment_method": first_ticket.tier.payment_method,
    }

    # Fetch staff ONCE for all tickets
    staff_and_owners = list(
        get_staff_for_notification(event.organization_id, NotificationType.STAFF_TICKET_CREATED, event_id=event.id)
    )

    # Send notifications for each ticket
    holder_known = is_known_holder(event.organization, first_ticket.user)  # one user per batch
    note_ticket = next((tk for tk in tickets if not tk.is_group_companion), None)  # one note per purchase
    for ticket in tickets:
        if ticket.is_group_companion:
            continue  # One purchase email per group, sent for the lead (#1770)
        # What this ticket ACTUALLY cost, not the tier's list price: a PWYC amount,
        # a discounted unit or a price-category seat all diverge from ``tier.price``,
        # and the buyer's email must not quote a number they did not pay. Spec §5.5's
        # read-side rule, via the same helper the refund ceiling and wallet passes use.
        # A paid online cart returns above (``action`` is None). The online-tier tickets that
        # reach here come from the free checkout (``free=True``: a zeroed cart or a comp), and
        # ``_free_checkout`` stamps their ``price_paid`` (0.00), so the ``Payment``-row
        # carve-out that helper documents cannot apply.
        ticket_price = recorded_or_resolved_price(ticket.tier, ticket.seat, ticket.price_paid)
        shared_context = {
            **base_context,
            "ticket_id": str(ticket.id),
            "ticket_reference": str(ticket.id),
            "ticket_status": ticket.status,
            "quantity": 1,
            # Tier-derived: a multi-tier cart (#846) spans tiers, so each email
            # must name ITS ticket's tier, price and payment instructions.
            "tier_name": ticket.tier.name,
            "tier_price": str(ticket_price),
            "manual_payment_instructions": ticket.tier.manual_payment_instructions,
            "total_price": str(ticket_price),
            "frontend_url": frontend_url,
            **group_context(ticket),
        }
        # The holder's copy respects their address visibility; staff get the full location.
        event_location, address_url = get_event_location_for_user(event, ticket.user)
        ticket_context = {**shared_context, "event_location": event_location}
        if address_url:
            ticket_context["address_url"] = address_url
        if ticket.status == Ticket.TicketStatus.PENDING:
            # Same rule as the single-ticket path: no attachments before payment.
            ticket_context["include_pdf"] = False
            ticket_context["include_ics"] = False
            ticket_context["include_pkpass"] = False

        # Notify ticket holder
        notification_requested.send(
            sender=Ticket,
            user=ticket.user,
            notification_type=NotificationType.TICKET_CREATED,
            context=ticket_context,
        )

        # Notify staff/owners
        staff_context = {
            **shared_context,
            **_staff_location_context(event),
            "ticket_holder_name": staff_holder_name(ticket, known=holder_known),
            "ticket_holder_email": holder_email(ticket),
            **(_staff_note_context(ticket) if ticket is note_ticket else {}),
        }
        notify_org_staff(
            organization_id=event.organization_id,
            notification_type=NotificationType.STAFF_TICKET_CREATED,
            context=staff_context,
            sender=Ticket,
            # Reuse the list hoisted above: one staff query for the whole batch.
            recipients=staff_and_owners,
        )


def _send_ticket_activated_notification(ticket: Ticket, old_status: str) -> None:
    """Send notification when ticket is activated.

    Notifies the ticket holder when their ticket status changes to ACTIVE.
    For online payments (PENDING→ACTIVE), skip this notification as the user
    already receives PAYMENT_CONFIRMATION from the payment service.

    Args:
        ticket: The ticket being activated
        old_status: The previous ticket status
    """
    if ticket.is_group_companion:
        return  # One email per group, sent for the lead (#1770)
    # Skip notification for online payment activations (user gets PAYMENT_CONFIRMATION instead)
    if old_status == Ticket.TicketStatus.PENDING and ticket.tier.payment_method == TicketTier.PaymentMethod.ONLINE:
        return

    context = _build_ticket_updated_context(ticket, old_status)

    notification_requested.send(
        sender=Ticket,
        user=ticket.user,
        notification_type=NotificationType.TICKET_UPDATED,
        context=context,
    )


def _send_ticket_cancelled_notifications(ticket: Ticket, old_status: str) -> None:
    """Send notifications when ticket is cancelled.

    Notifies both the ticket holder and organization staff/owners about the cancellation.

    Args:
        ticket: The ticket being cancelled
        old_status: The previous ticket status
    """
    if ticket.is_group_companion:
        return  # One cancellation per group, sent for the lead (#1770)
    base_context = _build_ticket_updated_context(ticket, old_status)
    context = {
        **base_context,
        # A cancellation email must not carry the ticket files — the PDF/pkpass
        # QR would still look like a valid pass for a now-dead ticket.
        "include_pdf": False,
        "include_ics": False,
        "include_pkpass": False,
    }

    # Notify ticket holder
    notification_requested.send(
        sender=Ticket,
        user=ticket.user,
        notification_type=NotificationType.TICKET_CANCELLED,
        context=context,
    )

    # Notify staff/owners with additional context
    staff_context = {
        **base_context,
        **_staff_location_context(ticket.event),
        "ticket_holder_name": staff_holder_name(ticket),
        "ticket_holder_email": holder_email(ticket),
    }
    notify_org_staff(
        organization_id=ticket.event.organization_id,
        event_id=ticket.event_id,
        notification_type=NotificationType.STAFF_TICKET_CANCELLED,
        context=staff_context,
        sender=Ticket,
    )


def _handle_ticket_status_change(ticket: Ticket, old_status: str | None) -> None:
    """Handle notifications for ticket status changes."""
    if not old_status or old_status == ticket.status:
        return

    if ticket.status == Ticket.TicketStatus.ACTIVE:
        _send_ticket_activated_notification(ticket, old_status)

        # If payment was just completed (PENDING→ACTIVE), notify staff/owners
        if old_status == Ticket.TicketStatus.PENDING and not ticket.is_group_companion:
            staff_context = {
                **_build_ticket_created_context(ticket, for_staff=True),
                "ticket_holder_name": staff_holder_name(ticket),
                "ticket_holder_email": holder_email(ticket),
                # Set by the Stripe webhook. A manual confirmation does not repeat the note.
                **(_staff_note_context(ticket) if getattr(ticket, "_carries_purchase_note", False) else {}),
            }
            notify_org_staff(
                organization_id=ticket.event.organization_id,
                event_id=ticket.event_id,
                notification_type=NotificationType.STAFF_TICKET_CREATED,
                context=staff_context,
                sender=Ticket,
            )
    elif ticket.status == Ticket.TicketStatus.CANCELLED:
        # TICKET_CANCELLED fires for every cancellation. When a Stripe refund is
        # involved, the cancellation_service / Stripe webhook handler set
        # `ticket._refund_amount` + `ticket._refund_currency` so the same
        # notification surfaces the refund amount immediately. The separate
        # TICKET_REFUNDED notification is fired later from the Payment signal
        # (notifications/signals/payment.py) once the Stripe webhook flips
        # Payment.status to REFUNDED.
        _send_ticket_cancelled_notifications(ticket, old_status)


@receiver(pre_save, sender=Ticket)
def capture_ticket_old_status(sender: type[Ticket], instance: Ticket, **kwargs: t.Any) -> None:
    """Capture the old status value before save for change detection in post_save.

    NOTE: This pattern uses pre_save to fetch the old instance, which theoretically
    has a race condition if another transaction modifies the ticket between the read
    and the save. However, we don't expect concurrent modifications to ticket status
    in our current use cases, so this simpler approach is preferred over adding
    django-model-utils dependency for FieldTracker.
    """
    if instance.pk:
        try:
            old_instance = Ticket.objects.get(pk=instance.pk)
            if old_instance.status != instance.status:
                instance._old_status = old_instance.status  # type: ignore[attr-defined]
        except Ticket.DoesNotExist:
            logger.debug("ticket_not_found_for_old_status", pk=instance.pk)


@receiver(post_save, sender=Ticket)
def handle_ticket_notifications(sender: type[Ticket], instance: Ticket, created: bool, **kwargs: t.Any) -> None:
    """Send notifications for ticket lifecycle events.

    Note: This is one of multiple post_save handlers for Ticket model:
    - events.signals.attendance.handle_ticket_visibility_and_potluck: Handles visibility flags + potluck unclaiming
    - notifications.signals.ticket.handle_ticket_notifications: Sends notifications (this handler)
    - notifications.signals.waitlist.handle_ticket_waitlist_logic: Manages waitlist removal

    Visibility flags are handled by events.signals to avoid duplication.
    """
    if instance.held_pass_id is not None:
        # Series pass tickets get pass-level notifications instead of per-ticket
        # created/activated/cancelled ones (see notifications/signals/series_pass.py).
        # CHECKED_IN isn't handled by this module either way, so nothing is lost here.
        return

    def send_notifications() -> None:
        if created:
            _send_ticket_created_notifications(instance)
        else:
            # Check if old status was captured in pre_save
            if hasattr(instance, "_old_status"):
                _handle_ticket_status_change(instance, instance._old_status)

    # Independent of the other commit callbacks (#1488): a failure is logged and the later ones still run.
    on_commit_independent(
        send_notifications, "ticket_notifications_failed", ticket_id=str(instance.pk), event_id=str(instance.event_id)
    )


# Note: TICKET_REFUNDED notifications are handled by Payment model signals
# in the stripe service when a refund is processed, not by Ticket model
