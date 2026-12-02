"""Legacy admin-notification tasks, kept registered for messages queued by the previous release.

The admin pings now go through the webhooks engine (``webhooks.service.operator_events``). Remove in #1685.
"""

import typing as t

import structlog
from celery import shared_task

logger = structlog.get_logger(__name__)


class ForwardResult(t.TypedDict, total=False):
    """Outcome of a legacy admin-notification task."""

    status: t.Literal["forwarded", "skipped"]
    reason: str


@shared_task(name="accounts.tasks.notify_admin_new_user_joined", ignore_result=True)
def notify_admin_new_user_joined(
    user_id: str, user_email: str | None = None, is_guest: bool = False, converted: bool = False
) -> ForwardResult:
    """Forward a queued "user joined" message to the webhooks engine.

    Kept registered for messages queued by the previous release; remove in #1685.

    Args:
        user_id: UUID of the user who joined.
        user_email: Unused. The event reads the email from the user row.
        is_guest: Whether the user was a guest when the message was queued. This wins over the current
            flag, so a queued guest message and a later conversion message each emit their own event.
        converted: Whether a guest just became a registered user.

    Returns:
        ``forwarded``, or ``skipped`` when the user no longer exists.
    """
    from accounts.models import RevelUser
    from webhooks.service.operator_events import emit_user_joined

    user = RevelUser.objects.filter(pk=user_id).first()
    if user is None:
        return {"status": "skipped", "reason": "user_missing"}
    emit_user_joined(user, converted=converted, guest=is_guest)
    return {"status": "forwarded"}


@shared_task(name="accounts.tasks.notify_admin_new_user_joined_discord", ignore_result=True)
def notify_admin_new_user_joined_discord(is_guest: bool = False) -> ForwardResult:
    """Do nothing. Kept registered for messages queued by the previous release; remove in #1685.

    The forwarded event already reaches every subscribed destination, Discord included.
    """
    return {"status": "skipped", "reason": "moved_to_webhooks"}


@shared_task(name="accounts.tasks.notify_admin_new_referral_application", ignore_result=True)
def notify_admin_new_referral_application(application_id: str) -> ForwardResult:
    """Forward a queued referral-application message to the webhooks engine.

    Kept registered for messages queued by the previous release; remove in #1685.

    Returns:
        ``forwarded``, or ``skipped`` when the application no longer exists.
    """
    from accounts.models import ReferralApplication
    from webhooks.service.operator_events import emit_referral_application_submitted

    application = ReferralApplication.objects.filter(pk=application_id).first()
    if application is None:
        return {"status": "skipped", "reason": "application_missing"}
    emit_referral_application_submitted(application)
    return {"status": "forwarded"}
