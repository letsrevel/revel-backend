"""Signal handlers for notification system."""

import typing as t

import structlog
from django.db import transaction
from django.dispatch import receiver

from common.exception_logging import error_summary, traceback_without_text
from notifications.enums import ERASED_ACCOUNT_EMAIL_TYPES
from notifications.models import Notification
from notifications.service.dispatcher import create_notification
from notifications.signals import notification_requested

logger = structlog.get_logger(__name__)


@receiver(notification_requested)
def handle_notification_request(sender: t.Any, **kwargs: t.Any) -> Notification | None:
    """Handle notification_requested signal.

    Creates notification record and dispatches to async task.

    IMPORTANT: This handler MUST NOT raise exceptions to prevent crashes in endpoints/signals.
    All errors are logged extensively and swallowed.

    Expected kwargs:
        - notification_type: NotificationType enum value or string
        - user: RevelUser instance
        - context: dict matching the notification type's context schema

    Args:
        sender: Signal sender (usually the class that sent the signal)
        **kwargs: Signal arguments

    Returns:
        The stored notification, or None when nothing was stored. ``Signal.send`` gives it to the sender.
    """
    try:
        notification_type = kwargs.get("notification_type")
        user = kwargs.get("user")
        context = kwargs.get("context", {})

        if not notification_type or not user:
            logger.error(
                "invalid_notification_request",
                notification_type=notification_type,
                user_id=str(uid) if user and (uid := getattr(user, "id", None)) is not None else None,
                sender=sender.__name__ if hasattr(sender, "__name__") else str(sender),
                context_keys=sorted(map(str, context)) if isinstance(context, dict) else None,
            )
            return None

        if user.erased_at and notification_type not in ERASED_ACCOUNT_EMAIL_TYPES:
            return None  # the dispatcher would drop it (#1476): store nothing

        # Create notification
        notification = create_notification(
            notification_type=notification_type,
            user=user,
            context=context,
        )

        # Dispatch async
        from notifications.tasks import dispatch_notification

        transaction.on_commit(lambda: dispatch_notification.delay(str(notification.id)))

        logger.info(
            "notification_request_handled",
            notification_id=str(notification.id),
            notification_type=notification_type,
            user_id=str(user.id),
            sender=sender.__name__ if hasattr(sender, "__name__") else str(sender),
        )
        return notification
    except Exception as e:
        # CRITICAL: Never let notification errors crash endpoints/signals
        user = kwargs.get("user")
        logger.error(
            "notification_request_failed",
            notification_type=kwargs.get("notification_type"),
            user_id=str(uid) if user and (uid := getattr(user, "id", None)) is not None else None,
            sender=sender.__name__ if hasattr(sender, "__name__") else str(sender),
            context_keys=sorted(map(str, ctx)) if isinstance(ctx := kwargs.get("context"), dict) else None,
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        return None
