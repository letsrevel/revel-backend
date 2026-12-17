# src/telegram/tests/test_connect_freshness.py
"""connect_accounts refuses a link when the credentials changed after the request token was issued."""

import datetime as dt
import typing as t
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from common.auth_base import SessionRevoked
from telegram import service
from telegram.models import AccountOTP, TelegramUser

pytestmark = pytest.mark.django_db


def _setup(changed_at: dt.datetime | None) -> tuple[RevelUser, TelegramUser, AccountOTP]:
    user = RevelUser.objects.create_user(username="fresh", email="fresh@example.com", password="pw")
    RevelUser.objects.filter(pk=user.pk).update(credentials_changed_at=changed_at)
    user.refresh_from_db()
    tg_user = TelegramUser.objects.create(telegram_id=424242, telegram_username="fresh_tg")
    return user, tg_user, AccountOTP.objects.create(tg_user=tg_user)


def test_connect_refused_when_credentials_changed_after_token_issued() -> None:
    """A reset that commits while the request waits for the lock must not be overwritten by a link."""
    changed_at = timezone.now()
    user, tg_user, otp = _setup(changed_at)
    # The caller's in-memory user is stale (loaded before the reset): only the locked row knows the change.
    user.credentials_changed_at = None
    issued_at = int(changed_at.timestamp()) - 5

    with pytest.raises(SessionRevoked):
        service.connect_accounts(user, otp.otp, issued_at=issued_at)

    tg_user.refresh_from_db()
    assert tg_user.user_id is None
    otp.refresh_from_db()
    assert otp.used_at is None


@pytest.mark.parametrize("offset", [0, 5])
def test_connect_allowed_when_token_not_older_than_credentials(
    offset: int, django_capture_on_commit_callbacks: t.Any
) -> None:
    """Same second (whole-second iat) and later tokens link, as in the per-request auth."""
    changed_at = timezone.now()
    user, tg_user, otp = _setup(changed_at)
    with django_capture_on_commit_callbacks(execute=False):
        service.connect_accounts(user, otp.otp, issued_at=int(changed_at.timestamp()) + offset)
    tg_user.refresh_from_db()
    assert tg_user.user_id == user.pk


def test_connect_allowed_without_credentials_change(django_capture_on_commit_callbacks: t.Any) -> None:
    user, tg_user, otp = _setup(None)
    with django_capture_on_commit_callbacks(execute=False):
        service.connect_accounts(user, otp.otp, issued_at=1)
    tg_user.refresh_from_db()
    assert tg_user.user_id == user.pk


def test_connect_route_passes_the_token_iat_to_the_service(settings: t.Any) -> None:
    """The route hands the access token's ``iat`` to the service, so the check under the lock runs in production."""
    settings.FEATURE_TELEGRAM = True
    user, _tg_user, otp = _setup(None)
    access = RefreshToken.for_user(user).access_token  # type: ignore[attr-defined]
    client = Client(HTTP_AUTHORIZATION=f"Bearer {access}")

    with patch.object(service, "connect_accounts") as connect:
        response = client.post("/api/telegram/connect", data={"otp": otp.otp}, content_type="application/json")

    assert response.status_code == 200, response.content
    connect.assert_called_once()
    assert connect.call_args.kwargs["issued_at"] == access["iat"]
