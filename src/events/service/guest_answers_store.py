"""The answers of a guest that wait for their emailed confirmation link (#2118).

Nothing about them is in the database before the click. They wait in the cache under a random id of the request,
only as long as the confirmation token lives. This module also has the locks and the email limit of the flow.
"""

from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.utils.crypto import salted_hmac
from pydantic import BaseModel

from accounts.utils.email_normalization import normalize_email_for_matching
from events import schema

# The lifetime of the confirmation token, and of the answers that wait with it.
GUEST_ANSWERS_LIFETIME = timedelta(hours=24)

# The first key of the two-key advisory lock: it keeps these locks apart from other advisory-lock users.
_LOCK_CLASS = 7_314_005
_LIMIT_SALT = "events.guest_answers.email-limit"
_LIMIT_WINDOW = timedelta(hours=24)


class GuestAnswers(BaseModel):
    """One request of a guest that is not confirmed yet."""

    email: str
    first_name: str
    last_name: str
    pronouns: str
    language: str
    event_id: UUID
    event_token: str | None
    submissions: list[schema.GuestQuestionnaireAnswersSchema]


def _cache_key(batch: str) -> str:
    return f"guest-answers:{batch}"


def store(batch: str, entry: GuestAnswers) -> None:
    """Keep the answers of a request until their confirmation.

    Args:
        batch: The random id of the request.
        entry: The guest data and the answers.
    """
    cache.set(_cache_key(batch), entry.model_dump_json(), timeout=int(GUEST_ANSWERS_LIFETIME.total_seconds()))


def load(batch: str) -> GuestAnswers | None:
    """The waiting answers of a request, or None when they are gone."""
    raw: str | None = cache.get(_cache_key(batch))
    return None if raw is None else GuestAnswers.model_validate_json(raw)


def discard(batch: str) -> None:
    """Delete the waiting answers of a request."""
    cache.delete(_cache_key(batch))


def _lock(key: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [_LOCK_CLASS, key])


def lock_batch(batch: str) -> None:
    """Hold the lock of a request to the end of the transaction: a confirm and a delete run one after the other."""
    _lock(f"batch:{batch}")


def lock_address(email: str) -> None:
    """Hold the lock of an address to the end of the transaction: two confirmations make one guest."""
    _lock(f"email:{email.lower()}")


def take_email_slot(email: str) -> bool:
    """Count one confirmation email for an address.

    Args:
        email: The address.

    Returns:
        True while the address is within its limit of 24 hours. The window starts with the first email.
    """
    # A keyed hash: no address in the cache.
    digest = salted_hmac(_LIMIT_SALT, normalize_email_for_matching(email), algorithm="sha256").hexdigest()
    key = f"guest-answers-email:{digest}"
    cache.add(key, 0, timeout=int(_LIMIT_WINDOW.total_seconds()))
    try:
        count = cache.incr(key)
    except ValueError:  # the window ended between the two calls
        cache.add(key, 1, timeout=int(_LIMIT_WINDOW.total_seconds()))
        count = 1
    return bool(count <= settings.GUEST_QUESTIONNAIRE_MAX_EMAILS_PER_ADDRESS_DAILY)
