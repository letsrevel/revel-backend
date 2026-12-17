"""The organization's daily budget of invitation emails to people without a Revel account (#1035)."""

import contextlib
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

# The counter must outlive the UTC day it names; the date in the key is what resets it.
_INVITE_CAP_COUNTER_TTL_SECONDS = 26 * 3600


def charge_cold_invite_budget(organization_id: UUID, count: int) -> None:
    """Charge ``count`` invitation emails to people without an account against the organization's daily budget.

    There is one daily budget per organization. Event invitations and member-register invitations
    both draw on it. The caller works out ``count`` (addresses that have no account). Suppressed or
    opted-out addresses still count, and the budget is never refunded.

    Args:
        organization_id: The organization that sends the invitations.
        count: How many emails to people without an account the request would send.

    Raises:
        HttpError: 400 when the request would exceed the remaining budget; nothing is charged.
    """
    # ponytail: an error after the charge (same transaction) over-counts slightly, the safe side.
    # A per-org override would be a nullable ``Organization`` field read in place of the setting.
    cap = settings.PENDING_INVITATION_DAILY_CAP
    if not cap:
        return
    if not count:
        return
    # Fail-closed by design: if Redis is unreachable this raises (500). Invitation emails go out via
    # Celery, whose broker is the same Redis, so nothing could be sent during the outage anyway.
    key = f"invite-cap:{organization_id}:{timezone.now():%Y%m%d}"
    cache.add(key, 0, timeout=_INVITE_CAP_COUNTER_TTL_SECONDS)
    try:
        spent = cache.incr(key, count)
    except ValueError:  # key expired/evicted between add() and incr(): start today's count afresh
        # add(), not set(): if a concurrent request recreated the key first, keep its charge.
        if cache.add(key, count, timeout=_INVITE_CAP_COUNTER_TTL_SECONDS):
            spent = count
        else:
            spent = cache.incr(key, count)
    if spent > cap:
        with contextlib.suppress(ValueError):  # key gone since incr(): nothing left to refund
            cache.decr(key, count)
        raise HttpError(
            400,
            str(
                _(
                    "This would email {count} people who don't have a Revel account yet, but your "
                    "organization can invite only {remaining} more today (limit {cap} per day, resets "
                    "at midnight UTC). Invite fewer people or try again tomorrow."
                )
            ).format(count=count, remaining=max(cap - (spent - count), 0), cap=cap),
        )
