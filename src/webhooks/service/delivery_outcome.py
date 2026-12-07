"""What the delivery engine writes after a request: retry schedule, pauses, failure counters, auto-disable."""

import dataclasses
import typing as t
from datetime import datetime, timedelta
from uuid import UUID

import structlog
from django.db.models import DateTimeField, F, Value
from django.db.models.functions import Coalesce

from webhooks.models import Delivery, Destination
from webhooks.service import limits
from webhooks.service.org_notifications import notify_destination_disabled
from webhooks.types import Outcome

logger = structlog.get_logger(__name__)

RETRY_SCHEDULE = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(hours=1),
    timedelta(hours=6),
)
# The generic provider retries for about 22 h, because a customer endpoint may be down for a while.
GENERIC_RETRY_SCHEDULE = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
    timedelta(hours=12),
)
AUTO_DISABLE_FAILURES = 15
AUTO_DISABLE_AGE = timedelta(hours=24)
# A delivery older than this fails on a 429 instead of waiting for another pause.
RATE_LIMITED_MAX_AGE = timedelta(hours=24)
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 6 * 3600
ACTIVE = (Delivery.Status.PENDING, Delivery.Status.SENDING)


def retry_schedule(provider_key: str) -> tuple[timedelta, ...]:
    """Return the back-off delays of a provider. A delivery is tried once more than this tuple is long."""
    return GENERIC_RETRY_SCHEDULE if provider_key == Destination.Provider.GENERIC else RETRY_SCHEDULE


@dataclasses.dataclass(frozen=True)
class Result:
    """What one request produced. ``error_class`` is an exception type name or ``http_<status>``, never a message."""

    outcome: Outcome
    last_status: int | None
    error_class: str
    duration_ms: int
    retry_after: float | None = None


@dataclasses.dataclass
class DrainState:
    """Shared by the requests of one drain. ``stop`` ends the drain loop, ``resume_at`` is the pause end."""

    stop: bool = False
    resume_at: datetime | None = None


def release_unsent(ids: t.Iterable[UUID], resume_at: datetime) -> None:
    """Give claimed deliveries back without counting an attempt."""
    Delivery.objects.filter(id__in=list(ids), status=Delivery.Status.SENDING).update(
        status=Delivery.Status.PENDING, attempts=F("attempts") - 1, next_attempt_at=resume_at
    )


def fail_rows(ids: t.Iterable[UUID], error_class: str) -> None:
    """Mark claimed deliveries failed without touching the destination counters."""
    Delivery.objects.filter(id__in=list(ids), status=Delivery.Status.SENDING).update(
        status=Delivery.Status.FAILED, error_class=error_class
    )


def disable_destination(destination: Destination, reason: str, state: DrainState) -> None:
    """Disable the destination and skip its open deliveries. The reason never contains a URL."""
    changed = Destination.objects.filter(pk=destination.pk, enabled=True).update(
        enabled=False,
        disabled_reason=reason,
        owner_review_required=False,  # Only an enabled row: a marker here is stale.
    )
    if changed and destination.scope == Destination.Scope.ORGANIZATION:
        notify_destination_disabled(destination, reason)
    Delivery.objects.filter(destination_id=destination.pk, status__in=ACTIVE).update(status=Delivery.Status.SKIPPED)
    state.stop = True
    logger.warning(
        "webhooks_destination_disabled",
        destination_id=str(destination.pk),
        provider=destination.provider,
        reason=reason,
    )


def _record_failure(destination: Destination, now: datetime, state: DrainState) -> None:
    """Count one failed request. Disable the destination after a long run of failures."""
    Destination.objects.filter(pk=destination.pk).update(
        consecutive_failures=F("consecutive_failures") + 1,
        first_failure_at=Coalesce("first_failure_at", Value(now, output_field=DateTimeField())),
    )
    row = Destination.objects.filter(pk=destination.pk).values_list("consecutive_failures", "first_failure_at").first()
    if row is None:  # The destination was deleted during the request.
        return
    failures, first = row
    if failures >= AUTO_DISABLE_FAILURES and first is not None and first <= now - AUTO_DISABLE_AGE:
        disable_destination(destination, f"failing: {AUTO_DISABLE_FAILURES} consecutive failures over 24 h", state)


def _schedule_retries(destination: Destination, ids: tuple[UUID, ...], fields: dict[str, t.Any], now: datetime) -> None:
    """Back off each delivery by its own attempt count. ``attempts`` already counts this try."""
    schedule = retry_schedule(destination.provider)
    by_attempts: dict[int, list[UUID]] = {}
    rows = Delivery.objects.filter(id__in=ids, status=Delivery.Status.SENDING).values_list("id", "attempts")
    for delivery_id, attempts in rows:
        by_attempts.setdefault(attempts, []).append(delivery_id)
    for attempts, group in by_attempts.items():
        guarded = Delivery.objects.filter(id__in=group, status=Delivery.Status.SENDING)
        if attempts <= len(schedule):
            guarded.update(status=Delivery.Status.PENDING, next_attempt_at=now + schedule[attempts - 1], **fields)
        else:
            guarded.update(status=Delivery.Status.FAILED, **fields)


def apply_result(
    destination: Destination, ids: tuple[UUID, ...], result: Result, state: DrainState, now: datetime
) -> None:
    """Write the outcome of one request to its deliveries and to the destination."""
    fields: dict[str, t.Any] = {
        "last_status": result.last_status,
        "duration_ms": result.duration_ms,
        "error_class": result.error_class,
    }
    guarded = Delivery.objects.filter(id__in=ids, status=Delivery.Status.SENDING)
    if result.outcome is Outcome.SUCCESS:
        guarded.update(status=Delivery.Status.SUCCEEDED, **fields)
        Destination.objects.filter(pk=destination.pk).exclude(
            consecutive_failures=0, first_failure_at__isnull=True
        ).update(consecutive_failures=0, first_failure_at=None)
        limits.clear_rate_limited(destination.pk)
    elif result.outcome is Outcome.RETRY:
        _schedule_retries(destination, ids, fields, now)
        _record_failure(destination, now, state)
    elif result.outcome is Outcome.RATE_LIMITED:
        streak = limits.note_rate_limited(destination.pk)
        if result.retry_after is None:
            # Without a value from the provider, the pause doubles for each 429 in a row.
            seconds: float = DEFAULT_RETRY_AFTER * 2 ** min(streak - 1, 20)
        else:
            seconds = result.retry_after
        seconds = min(max(seconds, 1), MAX_RETRY_AFTER)
        state.resume_at = now + timedelta(seconds=seconds)
        state.stop = True
        # Fail the old rows first, so the give-back below skips them (it filters on SENDING).
        guarded.filter(created_at__lte=now - RATE_LIMITED_MAX_AGE).update(status=Delivery.Status.FAILED, **fields)
        guarded.update(
            status=Delivery.Status.PENDING,
            attempts=F("attempts") - 1,
            next_attempt_at=state.resume_at,
            **fields,
        )
        Destination.objects.filter(pk=destination.pk).update(paused_until=state.resume_at)
    elif result.outcome is Outcome.GONE:
        guarded.update(status=Delivery.Status.FAILED, **fields)
        disable_destination(destination, f"gone: {result.error_class}", state)
    else:
        guarded.update(status=Delivery.Status.FAILED, **fields)
        _record_failure(destination, now, state)
    log = logger.info if result.outcome is Outcome.SUCCESS else logger.warning
    log(
        "webhooks_delivery_sent" if result.outcome is Outcome.SUCCESS else "webhooks_delivery_failed",
        destination_id=str(destination.pk),
        provider=destination.provider,
        deliveries=len(ids),
        outcome=result.outcome.value,
        last_status=result.last_status,
        duration_ms=result.duration_ms,
    )
