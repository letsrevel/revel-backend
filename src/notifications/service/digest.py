"""Notification digest service for batching notifications."""

import html
import re
import typing as t
from collections.abc import Iterable
from datetime import UTC, datetime, time, timedelta
from enum import Enum, auto
from uuid import UUID

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import ngettext

from accounts.models import RevelUser
from common.exception_logging import error_summary, traceback_without_text
from common.templatetags.markdown_tags import markdown
from common.utils import render_plain_text
from notifications.enums import (
    GUEST_REQUIRED_EMAIL_TYPES,
    MANDATORY_TYPES,
    TRANSACTIONAL_TYPES,
    DeliveryChannel,
    DeliveryStatus,
    NotificationType,
)
from notifications.models import Notification, NotificationDelivery, NotificationPreference
from notifications.service.email_policy import may_email, suppression_for
from notifications.service.preferences import get_or_create_preferences
from notifications.utils import drop_gfm_tilde_escape, format_datetime, map_outside_code_spans

logger = structlog.get_logger(__name__)

# How long the dispatcher has to record the email of a type that never waits for the digest.
_IMMEDIATE_EMAIL_GRACE = timedelta(hours=1)
# How long after the grace period the hourly task still dispatches a lost result of a guest again.
_GUEST_RESULT_RECOVERY = timedelta(hours=24)
# A digest starts this long before the last sweep that served the user: a notification can be committed some time after
# its ``created_at``. It repeats nothing: a notification with an email delivery is never pending.
_DIGEST_OVERLAP = timedelta(hours=1)
# A daily or weekly digest may go out this long before its send time.
_SEND_TIME_TOLERANCE = timedelta(minutes=30)


class DigestResult(Enum):
    """What :func:`send_due_digest` did for one user."""

    SENT = auto()
    NOT_SENT = auto()
    NOTHING_RENDERED = auto()


class DigestNotification(t.TypedDict):
    """Structure for a single notification row in a digest."""

    title: str
    text_body: str
    html_body: str
    created_at_formatted: str
    url: str


class DigestGroup(t.TypedDict):
    """A group of digest notifications sharing the same type."""

    label: str
    notification_type: str
    notifications: list[DigestNotification]


class NotificationDigest:
    """Service for building and sending notification digests."""

    def __init__(self, user: RevelUser, notifications: Iterable[Notification]):
        """Initialize digest.

        Args:
            user: User to send digest to
            notifications: Notifications to include. They are read once, here.
        """
        self.user = user
        self.notifications = sorted(notifications, key=lambda notification: notification.created_at)

    def build_digest_content(self) -> tuple[str, str, str]:
        """Build digest email content.

        Returns:
            Tuple of (subject, text_body, html_body), rendered in the user's language
            (Celery workers have no active language of their own).
        """
        with translation.override(self.user.language):
            return self._build_digest_content()

    def _build_digest_content(self) -> tuple[str, str, str]:
        """Render the digest; callers must have the recipient's language active."""
        from common.models import SiteSettings
        from notifications.service.unsubscribe import generate_unsubscribe_token

        site_settings = SiteSettings.get_solo()
        frontend_base_url = site_settings.frontend_base_url

        # First: it drops the notifications that cannot be rendered, and the count below must not include them.
        groups = self._build_notification_groups(frontend_base_url)
        total_count = len(self.notifications)

        # Build subject
        # Same msgid the digest templates emit via {% blocktranslate count counter=... %},
        # so the subject and the body share one catalog entry.
        subject = ngettext(
            "%(counter)s new notification",
            "%(counter)s new notifications",
            total_count,
        ) % {"counter": total_count}

        # Generate unsubscribe link
        unsubscribe_token = generate_unsubscribe_token(self.user)
        unsubscribe_link = f"{frontend_base_url}/unsubscribe?token={unsubscribe_token}"

        context = {
            "user": self.user,
            "total_count": total_count,
            "notification_groups": groups,
            "digest_date": timezone.now(),
            "frontend_url": frontend_base_url,
            "frontend_base_url": frontend_base_url,
            "unsubscribe_link": unsubscribe_link,
        }

        text_body = render_plain_text("notifications/emails/digest.txt", context)
        html_body = render_to_string("notifications/emails/digest.html", context)

        return subject, text_body, html_body

    def _build_notification_groups(self, frontend_base_url: str) -> list[DigestGroup]:
        """Group notifications by type, preserving chronological order within a group.

        Each group carries a human-readable label (the notification type's display
        name) and each row carries a CTA link derived from its context, so the
        template can render rich, actionable digest content.

        A notification that cannot be rendered is logged and removed from ``self.notifications``, so that it does not
        stop the digest of its user (#2105).

        Args:
            frontend_base_url: Base URL used to build per-item CTAs and fallbacks.

        Returns:
            List of DigestGroup, ordered by first appearance of each type.
        """
        groups: dict[str, DigestGroup] = {}

        rendered = []
        for notif in self.notifications:
            try:
                item = _build_digest_item(notif, frontend_base_url)
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                logger.error(
                    "digest_item_failed",
                    notification_id=str(notif.id),
                    notification_type=notif.notification_type,
                    error=error_summary(e),
                    exception=traceback_without_text(e),
                )
                continue
            rendered.append(notif)
            group = groups.setdefault(
                notif.notification_type,
                {
                    "label": _humanize_notification_type(notif.notification_type),
                    "notification_type": notif.notification_type,
                    "notifications": [],
                },
            )
            group["notifications"].append(item)

        self.notifications = rendered
        return list(groups.values())

    def publish(self, content: tuple[str, str, str]) -> None:
        """Queue the digest email.

        Args:
            content: The result of :meth:`build_digest_content`
        """
        from common.tasks import send_email
        from notifications.service.org_sender import build_list_unsubscribe_headers
        from notifications.service.unsubscribe import generate_unsubscribe_token

        subject, text_body, html_body = content

        # Type-less token: one-click turns email (and the digest) off altogether.
        headers = build_list_unsubscribe_headers(generate_unsubscribe_token(self.user))
        send_email.delay(to=self.user.email, subject=subject, body=text_body, html_body=html_body, headers=headers)

        logger.info(
            "digest_email_sent",
            user_id=str(self.user.id),
            notification_count=len(self.notifications),
        )


_NAME_MARKUP_ESCAPE = re.compile(r"\\([\\`*_\[\]~])")


def _unescape_names(body: str) -> str:
    """Remove the name escapes outside code spans, where instruction text keeps its literal backslashes."""
    return map_outside_code_spans(body, lambda chunk: _NAME_MARKUP_ESCAPE.sub(r"\1", chunk))


def _build_digest_item(notification: Notification, frontend_base_url: str) -> DigestNotification:
    """Render one row. All the work that the data of one notification can break is here, not in the templates."""
    # Resolve the best available title here (not in the template) so a row always has a heading even when title is
    # unrendered or the context carries no event name.
    title = (
        notification.title
        or notification.context.get("event_name")
        or _humanize_notification_type(notification.notification_type)
    )
    body = notification.body or ""
    return {
        "title": title,
        # Stored bodies are rendered from the in-app markdown template with autoescape on, so they hold entities
        # such as ``&amp;``. Undo that for the plain-text part only; the HTML part keeps the escaped values. Titles
        # are stored raw and need no decoding.
        "text_body": _unescape_names(html.unescape(body)),
        # Python-Markdown has no strikethrough, so it would print the GFM ``\~`` escape as is.
        "html_body": markdown(drop_gfm_tilde_escape(body)),
        "created_at_formatted": format_datetime(timezone.localtime(notification.created_at), "short"),
        "url": _build_notification_url(notification.context, frontend_base_url),
    }


def _humanize_notification_type(notification_type: str) -> str:
    """Return a human-readable label for a notification type.

    Falls back to a title-cased version of the raw value for any type that is no
    longer part of the enum (e.g. a deprecated type still present on old rows).

    Args:
        notification_type: Raw notification type value.

    Returns:
        Display label, e.g. "Event Reminder".
    """
    try:
        return str(NotificationType(notification_type).label)
    except ValueError:
        return notification_type.replace("_", " ").title()


def _build_notification_url(context: dict[str, t.Any], frontend_base_url: str) -> str:
    """Derive a CTA link for a digest row from its notification context.

    Prefers the most specific link available (event, then a generic action URL,
    then the subscription CTAs), falling back to the user's notifications page.
    Subscription contexts emit none of the first three keys, so without the
    subscription entries a digest row for them would lose its link entirely.

    Args:
        context: The notification's stored context.
        frontend_base_url: Base URL used for the fallback link.

    Returns:
        Absolute URL for the digest row's call to action.
    """
    url = (
        context.get("event_url")
        or context.get("frontend_url")
        or context.get("action_url")
        or context.get("manage_subscription_url")
        or context.get("revival_url")
    )
    if isinstance(url, str) and url:
        return url
    return f"{frontend_base_url}/notifications"


def get_pending_notifications_for_digest(user: RevelUser, since: datetime) -> QuerySet[Notification]:
    """Get notifications pending digest delivery.

    Only returns notifications that:
    - Were created since `since` timestamp. For a type that never waits, the window is one hour earlier: the
      email of a fresh one may not be recorded yet, and the next digest takes one that never got an email
    - Have no email delivery in any status (that email is on its way, or ``retry_failed_deliveries`` owns it)
    - User hasn't marked as read
    - Are not a result that a guest must get as its own email

    Args:
        user: User to get notifications for
        since: Start of lookback period

    Returns:
        QuerySet of pending notifications
    """
    immediate = Q(notification_type__in=MANDATORY_TYPES | TRANSACTIONAL_TYPES)
    immediate_window = Q(
        created_at__gte=since - _IMMEDIATE_EMAIL_GRACE, created_at__lt=timezone.now() - _IMMEDIATE_EMAIL_GRACE
    )
    # A digest row has no verdict and no personal links: see get_overdue_guest_results.
    never_in_digest = GUEST_REQUIRED_EMAIL_TYPES if user.guest else frozenset()
    return (
        Notification.objects.filter(user=user, read_at__isnull=True)
        .exclude(notification_type__in=never_in_digest)
        .filter((~immediate & Q(created_at__gte=since)) | (immediate & immediate_window))
        .exclude(deliveries__channel=DeliveryChannel.EMAIL)
        .order_by("created_at")
    )


def get_overdue_guest_results() -> QuerySet[Notification]:
    """Get the results that guests must get as their own email, but that have no email delivery after the grace period.

    The digest leaves them out, so the caller dispatches them again (#2118). The settings of the guest do not count.
    A result that a newer one of the same submission replaced is not in the list.

    Returns:
        QuerySet of notifications of the last 24 hours before the grace period
    """
    now = timezone.now()
    newer = Notification.objects.filter(
        user=OuterRef("user"),
        notification_type=OuterRef("notification_type"),
        context__submission_id=OuterRef("context__submission_id"),
        created_at__gt=OuterRef("created_at"),
    )
    return Notification.objects.filter(
        ~Exists(newer),
        user__guest=True,
        user__erased_at__isnull=True,
        notification_type__in=GUEST_REQUIRED_EMAIL_TYPES,
        created_at__gte=now - _GUEST_RESULT_RECOVERY - _IMMEDIATE_EMAIL_GRACE,
        created_at__lt=now - _IMMEDIATE_EMAIL_GRACE,
    ).exclude(deliveries__channel=DeliveryChannel.EMAIL)


def _last_served(prefs: NotificationPreference, now: datetime) -> datetime:
    """When a sweep last served the user.

    For a user that no sweep has seen yet, this is one hour ago, the full width of the window around a send time. So a
    slot is due only inside its window, and there is no older slot to catch up with.
    """
    return prefs.last_digest_at or now - 2 * _SEND_TIME_TOLERANCE


def should_send_digest_now(user: RevelUser) -> bool:
    """Check if a digest is due for the user.

    The latest slot is the current clock hour (hourly), or the latest send time that is at most 30 minutes ahead
    (daily, weekly on Mondays). It is due until a sweep has served it, so a late sweep still sends it (#2105).

    Args:
        user: User to check

    Returns:
        True if digest should be sent now
    """
    prefs = get_or_create_preferences(user)
    now = timezone.now()
    last = _last_served(prefs, now)

    if prefs.digest_frequency == NotificationPreference.DigestFrequency.IMMEDIATE:
        return False  # No digest for immediate mode

    if prefs.digest_frequency == NotificationPreference.DigestFrequency.HOURLY:
        return last < now.replace(minute=0, second=0, microsecond=0)

    local_now = timezone.localtime(now)
    preferred_time = time(prefs.digest_send_time.hour, prefs.digest_send_time.minute)
    weekly = prefs.digest_frequency == NotificationPreference.DigestFrequency.WEEKLY
    days = [local_now.date() + timedelta(days=offset) for offset in range(-7, 2)]
    # In UTC: arithmetic in one zone counts wall-clock time, which jumps on summer time days.
    targets = [
        datetime.combine(day, preferred_time, tzinfo=local_now.tzinfo).astimezone(UTC)
        for day in days
        if not weekly or day.weekday() == 0
    ]
    target = max(target for target in targets if target - _SEND_TIME_TOLERANCE <= now)

    return last < target - _SEND_TIME_TOLERANCE


def get_digest_lookback_period(frequency: str) -> timedelta:
    """Get the lookback period for digest based on frequency.

    Args:
        frequency: Digest frequency (hourly, daily, weekly)

    Returns:
        Timedelta for lookback period

    Raises:
        ValueError: If frequency is invalid
    """
    if frequency == NotificationPreference.DigestFrequency.HOURLY:
        return timedelta(hours=1)
    elif frequency == NotificationPreference.DigestFrequency.DAILY:
        return timedelta(days=1)
    elif frequency == NotificationPreference.DigestFrequency.WEEKLY:
        return timedelta(weeks=1)
    else:
        raise ValueError(f"Invalid digest frequency: {frequency}")


def get_digest_users() -> QuerySet[NotificationPreference]:
    """Get the preferences of the users who want a digest and have not opted out of email globally.

    Per-type opt-outs are applied per user in :func:`get_digest_items` (#1030). An erased account gets no
    digest (#1476).
    """
    return NotificationPreference.objects.exclude(
        digest_frequency=NotificationPreference.DigestFrequency.IMMEDIATE
    ).filter(
        silence_all_notifications=False,
        enabled_channels__contains=[DeliveryChannel.EMAIL],
        user__erased_at__isnull=True,
    )


def start_tracking_digest_users() -> None:
    """Prepare ``last_digest_at`` for a sweep.

    A user without a digest loses the value. If they turn the digest on again, they wait for the next send time, and
    that digest covers one period as usual, not the whole time without a digest. A digest user without a value gets
    one, so that a later sweep catches up when this one fails.
    """
    digest_users = get_digest_users()
    NotificationPreference.objects.filter(last_digest_at__isnull=False).exclude(
        pk__in=digest_users.values("pk")
    ).update(last_digest_at=None)
    NotificationPreference.objects.filter(last_digest_at__isnull=True, pk__in=digest_users.values("pk")).update(
        last_digest_at=timezone.now() - 2 * _SEND_TIME_TOLERANCE
    )


def get_digest_items(prefs: NotificationPreference) -> QuerySet[Notification]:
    """Get the notifications for the next digest of the user, restricted to the types they may be emailed.

    The digest covers one period, or the time since the last served sweep if that is longer.
    """
    now = timezone.now()
    period_start = now - get_digest_lookback_period(prefs.digest_frequency)
    since = min(period_start, _last_served(prefs, now)) - _DIGEST_OVERLAP
    emailable_types = [nt for nt in NotificationType if may_email(prefs.user, nt)]
    return get_pending_notifications_for_digest(prefs.user, since).filter(notification_type__in=emailable_types)


@transaction.atomic
def send_due_digest(prefs_id: UUID) -> DigestResult:
    """Send the digest of one user, if it is still due, and record it in the same transaction.

    The email is published before the commit, on purpose. A stop before the publish rolls everything back, and the
    next sweep sends the digest. A stop between the publish and the commit repeats the digest once. The other order
    would lose it with a record that says "sent". The email task reads nothing that this transaction writes.

    The lock on the preferences makes a second sweep wait, and then it finds the slot served. All settings are read
    after that lock. A notification that cannot be rendered is left out and gets no record; any other error rolls back.
    The locks on the notifications stop a dispatch from sending the same email at the same time.

    Args:
        prefs_id: Primary key of the user's notification preferences

    Returns:
        What happened. ``NOTHING_RENDERED`` is not an exception: that would roll back the served slot, and the same
        notifications would then block the digests of the user.
    """
    prefs = NotificationPreference.objects.select_for_update(no_key=True).filter(pk=prefs_id).first()
    if prefs is None or not prefs.is_channel_enabled(DeliveryChannel.EMAIL):
        return DigestResult.NOT_SENT
    # The user is loaded here, not joined above: that query can have waited for the lock, with an older user row.
    if prefs.user.erased_at or not should_send_digest_now(prefs.user):
        return DigestResult.NOT_SENT

    now = timezone.now()
    NotificationPreference.objects.filter(pk=prefs_id).update(last_digest_at=now)
    if suppression_for(prefs.user.email) is not None:
        return DigestResult.NOT_SENT

    # In pk order, as "mark all as read" does, so that the two cannot deadlock.
    locked = list(get_digest_items(prefs).order_by("pk").select_for_update(no_key=True, of=("self",)))
    # A dispatch can have recorded its email while the query above waited for the lock.
    emailed = set(
        NotificationDelivery.objects.filter(notification__in=locked, channel=DeliveryChannel.EMAIL).values_list(
            "notification_id", flat=True
        )
    )
    notifications = [notification for notification in locked if notification.pk not in emailed]
    if not notifications:
        return DigestResult.NOT_SENT
    digest = NotificationDigest(prefs.user, notifications)
    content = digest.build_digest_content()
    if not digest.notifications:
        return DigestResult.NOTHING_RENDERED

    NotificationDelivery.objects.bulk_create(
        NotificationDelivery(
            notification=notification,
            channel=DeliveryChannel.EMAIL,
            status=DeliveryStatus.SENT,
            delivered_at=now,
            metadata={"digest": True},
        )
        for notification in digest.notifications
    )
    digest.publish(content)
    return DigestResult.SENT
