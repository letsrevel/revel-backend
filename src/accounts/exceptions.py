"""Accounts-specific exceptions mapped to HTTP status codes.

The exception → status mapping lives in :mod:`accounts.exception_handlers`,
registered on the global API from :meth:`accounts.apps.AccountsConfig.ready`.
"""

import typing as t

from django.db import models

if t.TYPE_CHECKING:  # pragma: no cover - typing only
    from accounts.service.referral_cleanup import ReferralForfeitureSummary


class ReferralPayoutInFlightError(Exception):
    """Raised when a user still has ``PENDING`` referral payouts.

    Deleting the user now would race the disbursement task (a Stripe transfer may
    already be in flight), so the deletion task retries with backoff instead.
    Stale ``PENDING`` rows are reclaimed after an hour by ``process_referral_payouts``.
    """


class ReferralForfeitureConfirmationRequiredError(Exception):
    """Raised when account deletion would forfeit unpaid referral earnings.

    Carries the assessed :class:`~accounts.service.referral_cleanup.ReferralForfeitureSummary`
    so the exception handler can render a machine-readable 409 payload for the
    frontend's consequence screen. The user re-submits with ``force=true``.
    """

    def __init__(self, summary: "ReferralForfeitureSummary") -> None:
        """Store the assessed forfeiture summary for the exception handler."""
        self.summary = summary
        super().__init__("Referral forfeiture confirmation required")


OIDCErrorCode = t.Literal[
    "state", "provider", "denied", "unverified_email", "no_email", "banned", "inactive", "staff_tenant"
]


class OIDCLoginError(Exception):
    """Raised inside the OIDC start/callback flow. Carries a short machine code, never PII.

    Both routes are browser navigations, so the accounts exception handler turns it into a
    redirect to the frontend login page (``?error=oidc_<code>``) rather than a JSON body.
    """

    def __init__(self, code: OIDCErrorCode) -> None:
        """Store the machine-readable error code."""
        super().__init__(code)
        self.code: OIDCErrorCode = code


ReferralApplicationErrorCode = t.Literal[
    "referral_applications_disabled",
    "pending_application",
    "code_taken",
    "already_decided",
    "blocked_email",
    "open_invite",
    "already_active",
]


class ReferralApplicationError(Exception):
    """Base for referral application / invite failures.

    Raised with a translated ``detail`` message and a stable machine-readable ``code`` that
    the accounts exception handler renders as ``{"detail", "code"}`` (same shape as the
    referral-forfeiture 409), so clients branch on the code rather than on translated text.
    """

    code: ReferralApplicationErrorCode

    def __init__(self, message: str, *, code: ReferralApplicationErrorCode | None = None) -> None:
        """Store the message; ``code`` overrides the subclass default when given."""
        super().__init__(message)
        if code is not None:
            self.code = code


class ReferralApplicationsDisabledError(ReferralApplicationError):
    """Public applications are switched off in ``SiteSettings`` (404)."""

    code = "referral_applications_disabled"


class ReferralApplicationConflictError(ReferralApplicationError):
    """Pending duplicate, taken code, blocked email, open invite or invalid transition (409).

    Always raised with an explicit ``code``.
    """


class ReferralAlreadyActiveError(ReferralApplicationError):
    """The invitee already has an active referral code (409)."""

    code = "already_active"


class TurnstileFailedError(Exception):
    """Raised when a registration's Turnstile token is missing or rejected by Cloudflare (400)."""


class LinkTokenErrorCode(models.TextChoices):
    """Stable machine-readable reasons a single-use link token is refused. Renaming a value is breaking."""

    INVALID_TOKEN = "invalid_token"
    TOKEN_EXPIRED = "token_expired"


class LinkTokenError(Exception):
    """Raised when an emailed link token (verify, reset, confirm, unsubscribe...) cannot be used (400).

    The handler renders ``{"detail": <translated message>, "code": <code>}``. The message never
    carries decoder internals; those stay in the server log.
    """

    def __init__(self, code: LinkTokenErrorCode, message: str) -> None:
        """Store the machine code and the translated, user-safe message."""
        super().__init__(message)
        self.code = code


class LoginErrorCode(models.TextChoices):
    """Stable machine-readable reasons a login is refused after the credentials checked out. Renaming is breaking."""

    EMAIL_NOT_VERIFIED = "email_not_verified"
    TOTP_LOCKED = "totp_locked"
    PASSWORD_LOCKED = "password_locked"


class EmailNotVerifiedError(Exception):
    """Raised when a non-guest account whose email is not verified tries to start or refresh a session (403).

    The handler renders ``{"detail": <translated message>, "code": "email_not_verified"}``. Clients
    branch on ``code`` (e.g. to offer a resend of the verification link); ``detail`` is translated text.
    """

    code = LoginErrorCode.EMAIL_NOT_VERIFIED


class TOTPLockedError(Exception):
    """Raised when an account's two-factor check is paused after too many wrong codes (429, ``totp_locked``).

    The handler renders ``{"detail": <translated message>, "code": "totp_locked"}`` plus a
    ``Retry-After`` header. While it is raised even a correct code is refused.
    """

    code = LoginErrorCode.TOTP_LOCKED

    def __init__(self, retry_after: int) -> None:
        """Store the seconds until the lock lifts (also sent as ``Retry-After``)."""
        super().__init__("Two-factor verification is locked")
        self.retry_after = retry_after


class PasswordLockedError(Exception):
    """Raised when enabling or disabling 2FA is paused after too many wrong passwords (429, ``password_locked``).

    The handler renders ``{"detail": <translated message>, "code": "password_locked"}`` plus a
    ``Retry-After`` header. While it is raised even the right password is refused.
    """

    code = LoginErrorCode.PASSWORD_LOCKED

    def __init__(self, retry_after: int) -> None:
        """Store the seconds until the lock lifts (also sent as ``Retry-After``)."""
        super().__init__("Password verification is locked")
        self.retry_after = retry_after


class EmailChangeErrorCode(models.TextChoices):
    """Stable machine-readable reasons an email-change confirmation is refused. Renaming a value is breaking."""

    EMAIL_TAKEN = "email_taken"
    EMAIL_CHANGE_SUPERSEDED = "email_change_superseded"


class EmailChangeError(Exception):
    """Raised when an email-change confirmation cannot be applied (400).

    The handler renders ``{"detail": <translated message>, "code": <code>}``. Clients branch on
    ``code``; ``detail`` is translated text and must not be matched on.
    """

    def __init__(self, code: EmailChangeErrorCode, message: str) -> None:
        """Store the machine code and the translated, user-safe message."""
        super().__init__(message)
        self.code = code
