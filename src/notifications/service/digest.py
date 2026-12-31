"""Notification digest service for batching notifications."""

import html
import re
import typing as t
from datetime import UTC, datetime, time, timedelta

import structlog
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import ngettext

from accounts.models import RevelUser
from common.utils import render_plain_text
from notifications.enums import (
    GUEST_REQUIRED_EMAIL_TYPES,
    MANDATORY_TYPES,
    TRANSACTIONAL_TYPES,
    DeliveryChannel,
    NotificationType,
)
from notifications.models import Notification, NotificationPreference
from notifications.service.preferences import get_or_create_preferences
from notifications.utils import drop_gfm_tilde_escape, format_datetime, map_outside_code_spans

logger = structlog.get_logger(__name__)

# How long the dispatcher has to record the email of a type that never waits for the digest.
_IMMEDIATE_EMAIL_GRACE = timedelta(hours=1)
# How long after the grace period the hourly task still dispatches a lost result of a guest again.
_GUEST_RESULT_RECOVERY = timedelta(hours=24)


class DigestNotification(t.TypedDict):
    """Structure for a single notification row in a digest."""

    title: str
    body: str
    notification_type: str
    created_at_formatted: str
    context: dict[str, t.Any]
    url: str


class DigestGroup(t.TypedDict):
    """A group of digest notifications sharing the same type."""

    label: str
    notification_type: str
    notifications: list[DigestNotification]


class NotificationDigest:
    """Service for building and sending notification digests."""

    def __init__(self, user: RevelUser, notifications: QuerySet[Notification]):
        """Initialize digest.

        Args:
            user: User to send digest to
            notifications: QuerySet of notifications to include
        """
        self.user = user
        self.notifications = notifications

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
        # Count totals
        total_count = self.notifications.count()

        # Build subject
        # Same msgid the digest templates emit via {% blocktranslate count counter=... %},
        # so the subject and the body share one catalog entry.
        subject = ngettext(
            "%(counter)s new notification",
            "%(counter)s new notifications",
            total_count,
        ) % {"counter": total_count}

        # Build bodies
        from common.models import SiteSettings
        from notifications.service.unsubscribe import generate_unsubscribe_token

        site_settings = SiteSettings.get_solo()
        frontend_base_url = site_settings.frontend_base_url

        # Group notifications by type (needs the base URL to build per-item CTAs)
        groups = self._build_notification_groups(frontend_base_url)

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

        # Stored bodies are rendered from the in-app markdown template with autoescape on, so
        # they hold entities such as ``&amp;``. Undo that for the plain-text part only; the HTML
        # part keeps the escaped values. Titles are stored raw and need no decoding.
        text_context = {**context, "notification_groups": _unescape_groups(groups)}
        text_body = render_plain_text("notifications/emails/digest.txt", text_context)

        # Python-Markdown has no strikethrough, so it would print the GFM ``\~`` escape as is.
        html_context = {**context, "notification_groups": _drop_tilde_escape(groups)}
        html_body = render_to_string("notifications/emails/digest.html", html_context)

        return subject, text_body, html_body

    def _build_notification_groups(self, frontend_base_url: str) -> list[DigestGroup]:
        """Group notifications by type, preserving chronological order within a group.

        Each group carries a human-readable label (the notification type's display
        name) and each row carries a CTA link derived from its context, so the
        template can render rich, actionable digest content.

        Args:
            frontend_base_url: Base URL used to build per-item CTAs and fallbacks.

        Returns:
            List of DigestGroup, ordered by first appearance of each type.
        """
        groups: dict[str, DigestGroup] = {}

        for notif in self.notifications.select_related("user").order_by("created_at"):
            notif_type = notif.notification_type

            if notif_type not in groups:
                groups[notif_type] = {
                    "label": _humanize_notification_type(notif_type),
                    "notification_type": notif_type,
                    "notifications": [],
                }

            label = groups[notif_type]["label"]
            # Resolve the best available title here (not in the template) so a row
            # always has a heading even when title is unrendered or the context
            # carries no event name.
            display_title = notif.title or notif.context.get("event_name") or label

            groups[notif_type]["notifications"].append(
                {
                    "title": display_title,
                    "body": notif.body or "",
                    "notification_type": notif_type,
                    "created_at_formatted": format_datetime(timezone.localtime(notif.created_at), "short"),
                    "context": notif.context,
                    "url": _build_notification_url(notif.context, frontend_base_url),
                }
            )

        return list(groups.values())

    def send_digest_email(self) -> bool:
        """Send digest email to user.

        Returns:
            True if digest was sent successfully
        """
        from common.tasks import send_email
        from notifications.service.org_sender import build_list_unsubscribe_headers
        from notifications.service.unsubscribe import generate_unsubscribe_token

        subject, text_body, html_body = self.build_digest_content()

        # Type-less token: one-click turns email (and the digest) off altogether.
        headers = build_list_unsubscribe_headers(generate_unsubscribe_token(self.user))
        send_email.delay(to=self.user.email, subject=subject, body=text_body, html_body=html_body, headers=headers)

        logger.info(
            "digest_email_sent",
            user_id=str(self.user.id),
            notification_count=self.notifications.count(),
        )

        return True


_NAME_MARKUP_ESCAPE = re.compile(r"\\([\\`*_\[\]~])")


def _unescape_names(body: str) -> str:
    """Remove the name escapes outside code spans, where instruction text keeps its literal backslashes."""
    return map_outside_code_spans(body, lambda chunk: _NAME_MARKUP_ESCAPE.sub(r"\1", chunk))


def _drop_tilde_escape(groups: list[DigestGroup]) -> list[DigestGroup]:
    """Return copies of ``groups`` whose bodies lack the GFM-only tilde escape (for Python-Markdown)."""
    return [
        {
            **group,
            "notifications": [{**item, "body": drop_gfm_tilde_escape(item["body"])} for item in group["notifications"]],
        }
        for group in groups
    ]


def _unescape_groups(groups: list[DigestGroup]) -> list[DigestGroup]:
    """Return copies of ``groups`` with each stored body's entities and name escapes decoded (plain-text use)."""
    return [
        {
            **group,
            "notifications": [
                {**item, "body": _unescape_names(html.unescape(item["body"]))} for item in group["notifications"]
            ],
        }
        for group in groups
    ]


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


def should_send_digest_now(user: RevelUser) -> bool:
    """Check if it's time to send digest to user based on their preferences.

    Hourly digests run on every sweep. Daily/weekly digests match the user's
    preferred send time, wrapping across midnight. The window is half-open
    (30 minutes before included, 30 minutes after excluded), so that one hourly
    sweep matches each send time.

    Args:
        user: User to check

    Returns:
        True if digest should be sent now
    """
    prefs = get_or_create_preferences(user)

    if prefs.digest_frequency == NotificationPreference.DigestFrequency.IMMEDIATE:
        return False  # No digest for immediate mode

    if prefs.digest_frequency == NotificationPreference.DigestFrequency.HOURLY:
        return True  # Hourly digests ignore daily/weekly send time

    now = timezone.localtime(timezone.now()).replace(second=0, microsecond=0)
    preferred_time = time(prefs.digest_send_time.hour, prefs.digest_send_time.minute)

    def since_target(target: datetime) -> timedelta:
        # In UTC: a subtraction in one zone counts wall-clock time, which jumps on summer time days.
        return now.astimezone(UTC) - target.astimezone(UTC)

    candidates = [
        datetime.combine(now.date() + timedelta(days=offset), preferred_time, tzinfo=now.tzinfo)
        for offset in (-1, 0, 1)
    ]
    nearest_target = min(candidates, key=lambda dt: abs(since_target(dt)))

    if not -timedelta(minutes=30) <= since_target(nearest_target) < timedelta(minutes=30):
        return False  # Not within send window

    # For weekly, also check day of week of the matched target window
    if prefs.digest_frequency == NotificationPreference.DigestFrequency.WEEKLY:
        if nearest_target.weekday() != 0:
            return False

    return True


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
