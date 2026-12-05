"""Whether an account changed a sign-in credential recently (#1668).

Sensitive actions (an organization ownership transfer) wait 48 hours after an email change, a password reset, a
two-factor change or a new sign-in identity: a takeover that just swapped a credential cannot use it at once.
"""

from datetime import timedelta

from django.utils import timezone

from accounts.models import RevelUser

SECURITY_RECENCY_WINDOW = timedelta(hours=48)


def changed_security_recently(user: RevelUser, window: timedelta = SECURITY_RECENCY_WINDOW) -> bool:
    """Whether any of the account's credential stamps is newer than ``window``.

    Args:
        user: The account, read fresh (lock it when the answer guards a write).
        window: How long a change blocks.

    Returns:
        True if the email, the password, two-factor authentication or a linked identity changed within ``window``.
    """
    since = timezone.now() - window
    stamps = (user.email_changed_at, user.credentials_changed_at, user.totp_changed_at, user.identities_changed_at)
    return any(stamp is not None and stamp > since for stamp in stamps)
