# src/telegram/tests/test_service_connect.py
"""Tests for telegram.service.connect_accounts."""

import typing as t
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from telegram import service
from telegram.models import AccountOTP, TelegramUser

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
    """An account that is erased or waits for its deletion gets no blacklist entry linked (lock order, #1616)."""
    from django.utils import timezone

    from events.models import Blacklist, Organization

    owner = RevelUser.objects.create_user(username="bl_owner", email="bl_owner@example.com", password="pw")
    org = Organization.objects.create(name="Bl Org", slug="bl-org", owner=owner)
    user = RevelUser.objects.create_user(username="closing", email="closing@example.com", password="pw")
    entry = Blacklist.objects.create(organization=org, telegram_username="closing_tg", reason="x")
    RevelUser.objects.filter(pk=user.pk).update(**{field: timezone.now()})
    tg_user = TelegramUser.objects.create(telegram_id=555000111, telegram_username="closing_tg")
    otp = AccountOTP.objects.create(tg_user=tg_user)

    with patch.object(service, "send_message_task"):
        service.connect_accounts(user, otp.otp)

    entry.refresh_from_db()
    assert entry.user_id is None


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
