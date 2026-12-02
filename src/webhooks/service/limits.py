"""Drain lock and per-destination request limits. All state lives in the cache (Redis in production)."""

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog
from django.core.cache import cache

logger = structlog.get_logger(__name__)

# Longer than the Celery hard time limit (300 s), which bounds any drain: a live drain never loses the lock,
# and a killed one holds it for at most this long.
LOCK_TTL = 310
RATE_PER_MINUTE = 30
# ponytail: one fixed daily cap for every destination. Upgrade path: a per-destination setting.
DAILY_CAP = 1000
_RATE_TTL = 120
_DAILY_TTL = 48 * 3600
_RATE_LIMITED_TTL = 7 * 3600  # Outlives the longest pause (6 h), and every new 429 refreshes it.


def lock_key(destination_id: UUID) -> str:
    """Return the cache key of the drain lock of a destination."""
    return f"webhooks:drain:{destination_id}"


def acquire_lock(key: str) -> str | None:
    """Take the lock. Return our token, or None when somebody else holds the lock."""
    token = secrets.token_hex(16)
    return token if cache.add(key, token, LOCK_TTL) else None


def release_lock(key: str, token: str) -> None:
    """Delete the lock only when it still holds our token.

    The get-compare-delete is not atomic. The race is tiny and acceptable: the database claim
    (``select_for_update(skip_locked=True)`` plus the lease) is the correctness layer, the lock only saves work.
    """
    if cache.get(key) == token:
        cache.delete(key)


def _incr(key: str, ttl: int) -> int:
    cache.add(key, 0, ttl)
    try:
        return int(cache.incr(key))
    except ValueError:  # The key expired between add and incr.
        cache.set(key, 1, ttl)
        return 1


def take_request_slot(destination_id: UUID, now: datetime) -> datetime | None:
    """Count one HTTP request against the minute bucket and the daily cap.

    Returns:
        None when the request may go. Otherwise the time until which the destination must pause.
    """
    minute = int(now.timestamp()) // 60
    if _incr(f"webhooks:rate:{destination_id}:{minute}", _RATE_TTL) > RATE_PER_MINUTE:
        return datetime.fromtimestamp((minute + 1) * 60, tz=UTC)
    day = now.astimezone(UTC)
    if _incr(f"webhooks:daily:{destination_id}:{day:%Y%m%d}", _DAILY_TTL) > DAILY_CAP:
        logger.warning("webhooks_daily_cap_reached", destination_id=str(destination_id))
        return datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    return None


def _rate_limited_key(destination_id: UUID) -> str:
    return f"webhooks:429:{destination_id}"


def note_rate_limited(destination_id: UUID) -> int:
    """Count one more 429 in a row for the destination. Return the length of the streak.

    Not atomic on purpose: only the holder of the drain lock writes this key.
    """
    streak = int(cache.get(_rate_limited_key(destination_id), 0)) + 1
    cache.set(_rate_limited_key(destination_id), streak, _RATE_LIMITED_TTL)
    return streak


def clear_rate_limited(destination_id: UUID) -> None:
    """End the 429 streak of the destination."""
    cache.delete(_rate_limited_key(destination_id))
