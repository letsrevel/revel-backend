"""Turning 2FA on and off: both need the account password on top of the TOTP code (#1667).

The TOTP code itself is always checked through :func:`accounts.service.totp.verify_totp`, outside any
``transaction.atomic`` block (its lock bookkeeping must survive a refusal). Order of checks:

* disable: TOTP first (its lockout bounds guessing), then the password. A wrong password is never
  tried until the code is right, so the route is not a password oracle for a stolen session.
* enable: the password first. TOTP is not on yet, so the code bounds nothing here.

Both check the password behind a per-user failed-password budget (same shape as the TOTP lock:
reserved atomically, cache-backed, fails closed, not affected by ``DISABLE_THROTTLING``).
"""

import math
import time
import typing as t

import pyotp
import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from ninja_extra import status

from accounts.exceptions import PasswordLockedError
from accounts.models import RevelUser
from accounts.service import totp as totp_service

logger = structlog.get_logger(__name__)

PASSWORD_FAILURE_THRESHOLD = 5
PASSWORD_LOCK_SECONDS = 15 * 60


def _fail_key(user: RevelUser) -> str:
    return f"totp:pwfail:{user.pk}"


def _lock_key(user: RevelUser) -> str:
    return f"totp:pwlock:{user.pk}"


def _require_usable_password(user: RevelUser) -> None:
    # Same test as ``request_email_change``: OIDC-only and legacy ``password == ""`` accounts have none.
    if not (user.password and user.has_usable_password()):
        raise HttpError(400, str(_("Set a password before changing two-factor authentication.")))


def _raise_locked(unlock_at: float) -> t.NoReturn:
    raise PasswordLockedError(retry_after=min(PASSWORD_LOCK_SECONDS, max(1, math.ceil(unlock_at - time.time()))))


def check_password_budgeted(user: RevelUser, password: str) -> None:
    """Check ``password`` against a per-user failure budget.

    Raises:
        PasswordLockedError: The budget is spent, or this wrong password spent it.
        HttpError: 400 when the password is wrong.
    """
    lock_key, fail_key = _lock_key(user), _fail_key(user)
    if (unlock_at := cache.get(lock_key)) is not None:
        _raise_locked(unlock_at)

    # Reserve the attempt before checking: concurrent requests cannot exceed the budget.
    attempt = totp_service.reserve_attempt(fail_key)

    if attempt > PASSWORD_FAILURE_THRESHOLD:
        _lock(user, lock_key, fail_key)
    # A lock set after our first read (by the 5th attempt, which then reset the counter) still applies.
    if (unlock_at := cache.get(lock_key)) is not None:
        cache.delete(fail_key)
        _raise_locked(unlock_at)
    if user.check_password(password):
        cache.delete(fail_key)
        return
    logger.warning("totp_settings_bad_password", user_id=str(user.id))
    if attempt >= PASSWORD_FAILURE_THRESHOLD:
        _lock(user, lock_key, fail_key)
    raise HttpError(400, str(_("Incorrect password.")))


def _lock(user: RevelUser, lock_key: str, fail_key: str) -> t.NoReturn:
    unlock_at = time.time() + PASSWORD_LOCK_SECONDS
    if cache.add(lock_key, unlock_at, timeout=PASSWORD_LOCK_SECONDS):
        logger.warning("totp_password_locked", user_id=str(user.id))
    unlock_at = float(cache.get(lock_key, unlock_at))
    cache.delete(fail_key)
    _raise_locked(unlock_at)


def rotate_totp_secret(user: RevelUser) -> RevelUser:
    """Issue a new secret for a 2FA setup: the last QR code that was shown is the one that works.

    Enabling verifies the code against the stored secret. The write is conditional on 2FA
    being off in the database, so a setup call that loaded the user before a parallel enable
    committed cannot replace the secret of the 2FA that is now on.

    Raises:
        HttpError: 400 when 2FA is already on.
    """
    secret = pyotp.random_base32()
    if not RevelUser.objects.filter(pk=user.pk, totp_active=False).update(totp_secret=secret):
        raise HttpError(400, str(_("OTP is already enabled.")))
    user.totp_secret = secret
    return user


def _lock_own_account(user: RevelUser, *fields: str) -> RevelUser:
    """Lock the caller's own account row (``FOR NO KEY UPDATE``) and read ``fields`` from it.

    Raises:
        HttpError: 403 when the account was deleted after the request signed in (#1701).
    """
    locked = RevelUser.objects.select_for_update(no_key=True).only(*fields or ("pk",)).filter(pk=user.pk).first()
    if locked is None:
        raise HttpError(status.HTTP_403_FORBIDDEN, str(_("This account is being deleted.")))
    return locked


def enable_totp(user: RevelUser, otp: str, password: str) -> RevelUser:
    """Activate 2FA after the password and the TOTP code both check out.

    Raises:
        HttpError: 400 without a usable password or with a wrong one, 403 for a wrong code or a
            secret that a parallel setup call replaced.
        PasswordLockedError: Too many wrong passwords (429, ``password_locked``).
        TOTPLockedError: Too many wrong codes (429, ``totp_locked``).
    """
    _require_usable_password(user)
    if user.totp_active:
        raise HttpError(400, str(_("OTP is already enabled.")))
    check_password_budgeted(user, password)
    if not totp_service.verify_totp(user, otp, reason="enable"):
        raise HttpError(status.HTTP_403_FORBIDDEN, str(_("Invalid OTP")))
    # A parallel GET /otp/setup can replace the secret after the code was checked. Turning 2FA on
    # with a secret the user never scanned would lock them out, so compare under a row lock. The
    # secret field is encrypted (not comparable in SQL), and verify_totp stays outside this block.
    with transaction.atomic():
        current = _lock_own_account(user, "totp_secret", "totp_active")
        if current.totp_active or current.totp_secret != user.totp_secret:
            raise HttpError(status.HTTP_403_FORBIDDEN, str(_("Invalid OTP")))
        user.totp_active = True
        user.totp_changed_at = timezone.now()
        # Only these fields: the row can have changed since sign-in.
        user.save(update_fields=["totp_active", "totp_changed_at"])
    return user


def disable_totp(user: RevelUser, otp: str, password: str) -> RevelUser:
    """Deactivate 2FA after the TOTP code (checked first, with its lockout) and the password.

    Raises:
        HttpError: 400 without a usable password or with a wrong one, 403 for a wrong code.
        PasswordLockedError: Too many wrong passwords (429, ``password_locked``).
        TOTPLockedError: Too many wrong codes (429, ``totp_locked``).
    """
    _require_usable_password(user)
    if not totp_service.verify_totp(user, otp, reason="disable"):
        raise HttpError(status.HTTP_403_FORBIDDEN, str(_("Invalid OTP")))
    check_password_budgeted(user, password)
    with transaction.atomic():
        _lock_own_account(user)
        user.totp_active = False
        user.totp_changed_at = timezone.now()
        user.save(update_fields=["totp_active", "totp_changed_at"])
    return user
