"""Thread-safe signal suppression for event-related side effects.

Uses `contextvars.ContextVar` instead of `post_save.disconnect()` to ensure
suppression is scoped to the current execution context (thread/coroutine),
not applied globally.
"""

import typing as t
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

__all__ = [
    "is_check_in_window_rules_suppressed",
    "is_default_tier_creation_suppressed",
    "is_event_notifications_suppressed",
    "is_membership_granted_suppressed",
    "is_outbound_events_suppressed",
    "suppress_check_in_window_rules",
    "suppress_default_tier_creation",
    "suppress_event_notifications",
    "suppress_event_notifications_to",
    "suppress_membership_granted",
    "suppress_outbound_events",
    "user_with_event_notifications_suppressed",
]

_suppress_check_in_window_rules: ContextVar[bool] = ContextVar("_suppress_check_in_window_rules", default=False)

_suppress_default_tier_creation: ContextVar[bool] = ContextVar("_suppress_default_tier_creation", default=False)

_suppress_event_notifications: ContextVar[bool] = ContextVar("_suppress_event_notifications", default=False)

_suppress_membership_granted: ContextVar[bool] = ContextVar("_suppress_membership_granted", default=False)

_suppress_outbound_events: ContextVar[bool] = ContextVar("_suppress_outbound_events", default=False)

_suppress_event_notifications_to: ContextVar[UUID | None] = ContextVar("_suppress_event_notifications_to", default=None)


def is_check_in_window_rules_suppressed() -> bool:
    """Return whether the rules against an empty check-in window are suppressed in this context."""
    return _suppress_check_in_window_rules.get()


def is_default_tier_creation_suppressed() -> bool:
    """Return whether default ticket-tier creation is suppressed in this context."""
    return _suppress_default_tier_creation.get()


def is_event_notifications_suppressed() -> bool:
    """Return whether event notifications are suppressed in this context."""
    return _suppress_event_notifications.get()


def is_membership_granted_suppressed() -> bool:
    """Return whether MEMBERSHIP_GRANTED is suppressed for access rows saved in this context."""
    return _suppress_membership_granted.get()


def user_with_event_notifications_suppressed() -> UUID | None:
    """Return the user who made the event change saved in this context, or ``None`` (admin, Celery, scripts)."""
    return _suppress_event_notifications_to.get()


def is_outbound_events_suppressed() -> bool:
    """Return whether outbound webhook events are suppressed in this context."""
    return _suppress_outbound_events.get()


@contextmanager
def suppress_check_in_window_rules() -> t.Iterator[None]:
    """Skip the rules against an empty check-in window for a lead-time opening and for tiers saved in this context.

    Two explicit times of an event are still compared.
    Used by `duplicate_event()`: a copy keeps the window of its source, and an old empty window must not stop the
    generation of a series (#1996). Also used for the default tier, which takes the event window as it is.
    """
    token = _suppress_check_in_window_rules.set(True)
    try:
        yield
    finally:
        _suppress_check_in_window_rules.reset(token)


@contextmanager
def suppress_default_tier_creation() -> t.Iterator[None]:
    """Suppress auto-creation of default ticket tier for events saved in this context.

    Used by `duplicate_event()` which copies tiers explicitly from the template.
    """
    token = _suppress_default_tier_creation.set(True)
    try:
        yield
    finally:
        _suppress_default_tier_creation.reset(token)


@contextmanager
def suppress_event_notifications() -> t.Iterator[None]:
    """Suppress EVENT_OPEN and follower notifications for events saved in this context.

    Used during batch materialization of recurring events to avoid notification spam.
    A single digest notification should be sent after the batch completes.
    """
    token = _suppress_event_notifications.set(True)
    try:
        yield
    finally:
        _suppress_event_notifications.reset(token)


@contextmanager
def suppress_membership_granted() -> t.Iterator[None]:
    """Suppress MEMBERSHIP_GRANTED (and MEMBERSHIP_CARD_UPDATED) for access rows written in this context.

    Used by the verified-email auto-link, which sends MEMBER_RECORD_LINKED instead (one message per organization).
    """
    token = _suppress_membership_granted.set(True)
    try:
        yield
    finally:
        _suppress_membership_granted.reset(token)


@contextmanager
def suppress_outbound_events() -> t.Iterator[None]:
    """Suppress outbound webhook events emitted in this context.

    Used by bulk operations (imports, seeding) that must not notify external destinations.
    """
    token = _suppress_outbound_events.set(True)
    try:
        yield
    finally:
        _suppress_outbound_events.reset(token)


@contextmanager
def suppress_event_notifications_to(user_id: UUID | None) -> t.Iterator[None]:
    """Send no EVENT_OPEN or EVENT_UPDATED to the user who changes an event in this context (#1769).

    The editor knows about their own change; other staff and participants are still notified. ``None`` (no known
    editor) suppresses nothing.
    """
    token = _suppress_event_notifications_to.set(user_id)
    try:
        yield
    finally:
        _suppress_event_notifications_to.reset(token)
