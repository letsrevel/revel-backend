# src/telegram/tests/test_service_connect.py
"""Tests for telegram.service.connect_accounts."""

import typing as t
from unittest.mock import patch

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from telegram import service
from telegram.models import AccountOTP, TelegramUser
from telegram.schema import TelegramOTPSchema

pytestmark = pytest.mark.django_db


def test_connect_accounts_escapes_display_name_in_welcome_message(
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The HTML-mode welcome message must not carry raw markup from the user's name."""
    user = RevelUser.objects.create_user(
        username="evil", email="evil@example.com", password="pw", first_name="<b>X</b>"
    )
    tg_user = TelegramUser.objects.create(telegram_id=987654321, telegram_username="evil_tg")
    otp = AccountOTP.objects.create(tg_user=tg_user)

    with patch.object(service, "send_message_task") as task:
        with django_capture_on_commit_callbacks(execute=True):
            service.connect_accounts(user, otp.otp)

    message = task.delay.call_args.kwargs["message"]
    assert "&lt;b&gt;X&lt;/b&gt;" in message
    assert "<b>X</b>" not in message


@pytest.mark.parametrize("field", ["deletion_requested_at", "erased_at"])
def test_connect_accounts_does_not_link_blacklist_entries_of_a_closing_account(field: str) -> None:
    """An account that is erased or waits for its deletion is refused: no link, no blacklist entry, OTP kept (#1616)."""
    from django.utils import timezone

    from events.models import Blacklist, Organization

    owner = RevelUser.objects.create_user(username="bl_owner", email="bl_owner@example.com", password="pw")
    org = Organization.objects.create(name="Bl Org", slug="bl-org", owner=owner)
    user = RevelUser.objects.create_user(username="closing", email="closing@example.com", password="pw")
    entry = Blacklist.objects.create(organization=org, telegram_username="closing_tg", reason="x")
    RevelUser.objects.filter(pk=user.pk).update(**{field: timezone.now()})
    tg_user = TelegramUser.objects.create(telegram_id=555000111, telegram_username="closing_tg")
    otp = AccountOTP.objects.create(tg_user=tg_user)

    from ninja.errors import HttpError

    with patch.object(service, "send_message_task") as send, pytest.raises(HttpError) as exc:
        service.connect_accounts(user, otp.otp)

    assert exc.value.status_code == 400
    entry.refresh_from_db()
    assert entry.user_id is None
    tg_user.refresh_from_db()
    assert tg_user.user_id is None
    otp.refresh_from_db()
    assert otp.used_at is None
    send.delay.assert_not_called()


def test_connect_accounts_links_blacklist_entries_of_a_live_account() -> None:
    from events.models import Blacklist, Organization

    owner = RevelUser.objects.create_user(username="bl_owner2", email="bl_owner2@example.com", password="pw")
    org = Organization.objects.create(name="Bl Org 2", slug="bl-org-2", owner=owner)
    user = RevelUser.objects.create_user(username="live", email="live@example.com", password="pw")
    entry = Blacklist.objects.create(organization=org, telegram_username="live_tg", reason="x")
    tg_user = TelegramUser.objects.create(telegram_id=555000112, telegram_username="live_tg")
    otp = AccountOTP.objects.create(tg_user=tg_user)

    with patch.object(service, "send_message_task"):
        service.connect_accounts(user, otp.otp)

    entry.refresh_from_db()
    assert entry.user_id == user.pk


def test_connect_accounts_refuses_an_otp_whose_row_already_has_a_user() -> None:
    """The lookup filter (user__isnull=True) finds no row when the row already has a user."""
    from ninja.errors import HttpError

    first = RevelUser.objects.create_user(username="otp_first", email="otp_first@example.com", password="pw")
    second = RevelUser.objects.create_user(username="otp_second", email="otp_second@example.com", password="pw")
    tg_user = TelegramUser.objects.create(telegram_id=555000113, telegram_username="otp_tg", user=first)
    otp = AccountOTP.objects.create(tg_user=tg_user)

    with patch.object(service, "send_message_task"), pytest.raises(HttpError) as exc:
        service.connect_accounts(second, otp.otp)

    assert exc.value.status_code == 400
    tg_user.refresh_from_db()
    assert tg_user.user_id == first.pk


def test_connect_accounts_rechecks_the_row_under_lock() -> None:
    """An admin attaches the row after the lookup and before the lock. The in-lock re-check refuses the move."""
    from ninja.errors import HttpError

    first = RevelUser.objects.create_user(username="race_first", email="race_first@example.com", password="pw")
    second = RevelUser.objects.create_user(username="race_second", email="race_second@example.com", password="pw")
    tg_user = TelegramUser.objects.create(telegram_id=555000114, telegram_username="race_tg")
    otp = AccountOTP.objects.create(tg_user=tg_user)

    def attach_then_report_not_banned(username: str) -> bool:
        # Runs after the lookup and before the transaction that holds the lock.
        TelegramUser.objects.filter(pk=tg_user.pk).update(user=first)
        return False

    with (
        patch.object(service, "send_message_task"),
        patch.object(service, "is_telegram_globally_banned", side_effect=attach_then_report_not_banned),
        pytest.raises(HttpError) as exc,
    ):
        service.connect_accounts(second, otp.otp)

    assert exc.value.status_code == 400
    tg_user.refresh_from_db()
    assert tg_user.user_id == first.pk


@pytest.mark.django_db
@pytest.mark.parametrize("otp", ["00000000\x00", "abcdefghi", "123-456-789"])
def test_connect_refuses_an_otp_with_other_characters(
    otp: str, django_user_model: type[RevelUser], settings: t.Any
) -> None:
    """Only digits and spaces pass: a NUL character never reaches the database (#1999)."""
    settings.FEATURE_TELEGRAM = True
    user = django_user_model.objects.create_user(username="otp@example.com", email="otp@example.com", password="pw")
    access = RefreshToken.for_user(user).access_token  # type: ignore[attr-defined]
    auth_client = Client(HTTP_AUTHORIZATION=f"Bearer {access}")

    response = auth_client.post(reverse("api:connect_account"), data={"otp": otp}, content_type="application/json")

    assert response.status_code == 422


@pytest.mark.parametrize("otp", ["123456789", "123 456 789", " 123456789 "])
def test_otp_schema_keeps_accepting_pasted_spaces(otp: str) -> None:
    assert TelegramOTPSchema(otp=otp).cleaned_otp() == "123456789"
