"""Retired admin recap tasks.

The daily admin recap is now the webhooks operator summary (``webhooks.dispatch_due_summaries``). The three
task names stay registered so that messages queued by the previous release do not fail during the rolling
deploy. They do nothing. Removal: #1685.
"""

from celery import shared_task

from accounts.tasks.notifications import ForwardResult

SKIPPED: ForwardResult = {"status": "skipped", "reason": "moved_to_webhooks"}


@shared_task(name="events.tasks.send_admin_recap_pushover", ignore_result=True)
def send_admin_recap_pushover(message: str) -> ForwardResult:
    """Do nothing. Kept registered for messages queued by the previous release (removal in #1685)."""
    return SKIPPED.copy()


@shared_task(name="events.tasks.send_admin_recap_discord", ignore_result=True)
def send_admin_recap_discord(message: str) -> ForwardResult:
    """Do nothing. Kept registered for messages queued by the previous release (removal in #1685)."""
    return SKIPPED.copy()


@shared_task(name="events.tasks.send_daily_admin_recap", ignore_result=True)
def send_daily_admin_recap() -> ForwardResult:
    """Do nothing. Kept registered for messages queued by the previous release (removal in #1685).

    The recap is now the operator summary (``webhooks.dispatch_due_summaries``).
    """
    return SKIPPED.copy()
