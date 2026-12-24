"""Signal handlers for potluck notifications."""

import typing as t

import structlog
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from accounts.models import RevelUser
from common.models import SiteSettings
from common.utils import on_commit_independent
from events.models import Event, PotluckItem
from notifications.enums import NotificationType
from notifications.service.eligibility import get_eligible_users_for_event_notification, is_org_staff
from notifications.signals import notification_requested

logger = structlog.get_logger(__name__)


def _get_actor_name(instance: PotluckItem, action: str) -> str | None:
    """Get the name of the person who performed the action."""
    if action in ("created", "created_and_claimed") and instance.created_by:
        return instance.created_by.display_name
    if action == "claimed" and instance.assignee:
        return instance.assignee.display_name
    return None


def _build_potluck_context(instance: PotluckItem, action: str, user: RevelUser) -> dict[str, t.Any]:
    """Build notification context for potluck item."""
    event = instance.event
    frontend_base_url = SiteSettings.get_solo().frontend_base_url

    context: dict[str, t.Any] = {
        "potluck_item_id": str(instance.id),
        "item_name": instance.name,
        "event_id": str(event.id),
        "event_name": event.name,
        "organization_id": str(event.organization_id),
        "action": action,
        "event_url": f"{frontend_base_url}/events/{event.id}",
    }

    # Add item details
    context["item_type"] = instance.get_item_type_display()
    if instance.quantity:
        context["quantity"] = instance.quantity
    if instance.note:
        context["note"] = instance.note

    # Add actor name
    actor_name = _get_actor_name(instance, action)
    if actor_name:
        context["actor_name"] = actor_name

    # Check if recipient is organizer
    if event.organization:
        context["is_organizer"] = is_org_staff(user, event.organization)

    return context


@receiver(pre_save, sender=PotluckItem, dispatch_uid="potluck_item_remember_assignee")
def remember_previous_assignee(sender: type[PotluckItem], instance: PotluckItem, **kwargs: t.Any) -> None:
    """Snapshot the stored assignee so ``post_save`` can tell a claim change from a plain edit (#1806)."""
    update_fields = kwargs.get("update_fields")
    if update_fields is not None and not {"assignee", "assignee_id"} & set(update_fields):
        # The save does not write the assignee, so it cannot change it: no query, no notice.
        previous = instance.assignee_id
    elif instance.pk and not instance._state.adding:
        previous = PotluckItem.objects.filter(pk=instance.pk).values_list("assignee_id", flat=True).first()
    else:
        previous = None
    instance._previous_assignee_id = previous  # type: ignore[attr-defined]


@receiver(post_save, sender=PotluckItem, dispatch_uid="potluck_item_save_notification")
def handle_potluck_item_save(sender: type[PotluckItem], instance: PotluckItem, created: bool, **kwargs: t.Any) -> None:
    """Handle potluck item creation and updates."""
    event = instance.event

    if created:
        if not event.potluck_open:
            # A closed potluck takes new items silently (owner decision 2026-12-21, #1908).
            logger.info("potluck_item_created_silently", potluck_item_id=str(instance.id), event_id=str(event.id))
            return
        # Atomic create+claim: item was created with an assignee already set
        if instance.assignee:
            action = "created_and_claimed"
            notification_type = NotificationType.POTLUCK_ITEM_CREATED_AND_CLAIMED
            logger.info(
                "potluck_item_created_and_claimed",
                potluck_item_id=str(instance.id),
                event_id=str(event.id),
                assignee_id=str(instance.assignee_id),
            )
        else:
            action = "created"
            notification_type = NotificationType.POTLUCK_ITEM_CREATED
            logger.info("potluck_item_created", potluck_item_id=str(instance.id), event_id=str(event.id))
    else:
        # A plain edit (name, quantity, note) is silent: only an assignee change notifies.
        if getattr(instance, "_previous_assignee_id", None) == instance.assignee_id:
            return
        if instance.assignee:
            action = "claimed"
            notification_type = NotificationType.POTLUCK_ITEM_CLAIMED
        else:
            action = "unclaimed"
            notification_type = NotificationType.POTLUCK_ITEM_UNCLAIMED
        logger.info("potluck_item_updated", potluck_item_id=str(instance.id), event_id=str(event.id), action=action)

    def send_notifications() -> None:
        # The item went away before commit (an event-delete cascade, #1828): nothing to announce.
        if not PotluckItem.objects.filter(pk=instance.pk).exists():
            return
        # A cancelled event's own notice covers its potluck: an automatic release of every claim must not send
        # items x audience UNCLAIMED notices (#1828).
        if (
            notification_type == NotificationType.POTLUCK_ITEM_UNCLAIMED
            and Event.objects.filter(pk=event.pk, status=Event.EventStatus.CANCELLED).exists()
        ):
            return
        eligible_users = get_eligible_users_for_event_notification(event, notification_type)

        for user in eligible_users:
            context = _build_potluck_context(instance, action, user)
            notification_requested.send(
                sender=sender,
                user=user,
                notification_type=notification_type,
                context=context,
            )

    # Independent: an account deletion releases claims too, and its later after-commit steps must still run.
    on_commit_independent(
        send_notifications,
        "potluck_item_notifications_failed",
        potluck_item_id=str(instance.pk),
        event_id=str(event.pk),
    )


@receiver(post_delete, sender=PotluckItem)
def handle_potluck_item_delete(sender: type[PotluckItem], instance: PotluckItem, **kwargs: t.Any) -> None:
    """Handle potluck item deletion."""
    logger.info("potluck_item_deleted", potluck_item_id=str(instance.id), event_id=str(instance.event_id))
    event = instance.event

    def send_notifications() -> None:
        # An event delete cascades to its items: the event is gone at commit, so no per-item notice goes out.
        if not Event.objects.filter(pk=instance.event_id).exists():
            return
        eligible_users = get_eligible_users_for_event_notification(event, NotificationType.POTLUCK_ITEM_DELETED)

        for user in eligible_users:
            context = _build_potluck_context(instance, "deleted", user)
            notification_requested.send(
                sender=sender,
                user=user,
                notification_type=NotificationType.POTLUCK_ITEM_DELETED,
                context=context,
            )

    transaction.on_commit(send_notifications)
