# src/telegram/service.py
"""Telegram service layer."""

from html import escape

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from accounts.service.global_ban_service import (
    BAN_ERROR_MESSAGE,
    deactivate_user_for_ban,
    is_telegram_globally_banned,
)
from common.auth_base import SessionRevoked, token_predates_credentials
from telegram.bot import get_bot
from telegram.models import AccountOTP, TelegramUser
from telegram.signals import telegram_account_linked, telegram_account_unlinked
from telegram.tasks import send_message_task


def connect_accounts(user: RevelUser, otp: str, *, issued_at: int | None = None) -> None:
    """Links Revel and Telegram accounts via OTP.

    Args:
        user: RevelUser to link.
        otp: 9-digit OTP code from Telegram bot.
        issued_at: ``iat`` of the request's access token. When given, the link is refused if the account's
            credentials changed after that second (a reset can commit while the request waits for the lock).

    Raises:
        HttpError: 400 if account is already connected, OTP is invalid/expired, or the account is being deleted.
        SessionRevoked: 401 if the credentials changed after the request's token was issued.
    """
    # Check if user already has a linked Telegram account
    if TelegramUser.objects.filter(user=user).exists():
        raise HttpError(400, str(_("Your account is already connected to Telegram.")))

    # Find TelegramUser with matching valid OTP
    tg_user = (
        TelegramUser.objects.filter(
            account_otp__otp=otp,
            account_otp__expires_at__gt=timezone.now(),
            account_otp__used_at__isnull=True,
            user__isnull=True,
        )
        .select_related("account_otp")
        .first()
    )

    if not tg_user:
        raise HttpError(400, str(_("Invalid or expired OTP code.")))

    # Check if the Telegram account is globally banned
    if tg_user.telegram_username and is_telegram_globally_banned(tg_user.telegram_username):
        AccountOTP.objects.filter(tg_user=tg_user, used_at__isnull=True).update(used_at=timezone.now())
        deactivate_user_for_ban(user, reason=str(_("Connected banned Telegram account")))
        raise HttpError(403, str(BAN_ERROR_MESSAGE))

    # Link accounts
    tg_user.user = user
    with transaction.atomic():
        # Account row first (lock order: RevelUser -> Organization -> Blacklist). The link below locks organizations.
        state = (
            RevelUser.objects.select_for_update(no_key=True)
            .filter(pk=user.pk)
            .values_list("erased_at", "deletion_requested_at", "credentials_changed_at")
            .first()
        )
        if state is None or state[0] or state[1]:
            # Erased or waiting for its deletion: attach nothing, keep the OTP unused, send no welcome.
            raise HttpError(400, str(_("This account is being deleted.")))
        # Same rule as the per-request auth, re-checked under the lock: a reset may have committed since then.
        if token_predates_credentials(issued_at, state[2]):
            raise SessionRevoked
        # An admin can attach the row between the lookup above and this lock; then the OTP is not valid any more.
        if not TelegramUser.objects.select_for_update().filter(pk=tg_user.pk, user__isnull=True).exists():
            raise HttpError(400, str(_("Invalid or expired OTP code.")))
        tg_user.save(update_fields=["user", "updated_at"])
        AccountOTP.objects.filter(otp=otp).update(used_at=timezone.now())

        # Link any existing blacklist entries that match this telegram username
        if tg_user.telegram_username:
            from events.service.blacklist_service import link_blacklist_entries_by_telegram

            link_blacklist_entries_by_telegram(user, tg_user.telegram_username)

        transaction.on_commit(
            lambda: telegram_account_linked.send(sender=TelegramUser, user=user, telegram_user=tg_user)
        )

    # Send confirmation message to Telegram
    transaction.on_commit(
        lambda: send_message_task.delay(
            tg_user.telegram_id,
            message=f"✅ Account linked successfully!\n\nWelcome to Revel, {escape(user.display_name)}!",
        )
    )


def disconnect_account(user: RevelUser) -> None:
    """Disconnects Telegram account from Revel user.

    Args:
        user: RevelUser to disconnect from Telegram.

    Raises:
        HttpError: 400 if no Telegram account is linked.
    """
    tg_user = TelegramUser.objects.filter(user=user).first()

    if not tg_user:
        raise HttpError(400, str(_("No Telegram account is linked to your account.")))

    # Capture `user` before clearing tg_user.user, since the on_commit lambda
    # will see tg_user.user as None by the time it fires.
    tg_user.user = None
    with transaction.atomic():
        tg_user.save(update_fields=["user", "updated_at"])
        transaction.on_commit(
            lambda: telegram_account_unlinked.send(sender=TelegramUser, user=user, telegram_user=tg_user)
        )


async def _fetch_bot_username() -> str:
    """Fetch the bot username from the Telegram API, closing the HTTP session."""
    bot = get_bot()
    try:
        bot_user = await bot.get_me()
        return bot_user.username or ""
    finally:
        await bot.session.close()


def get_bot_name() -> str:
    """Get the bot name with caching.

    Retrieves the bot name from Telegram API and caches it for 24 hours
    to avoid unnecessary API calls.

    Returns:
        Bot name as string.
    """
    cache_key = "telegram:bot_name"

    cached_name = cache.get(cache_key)
    if cached_name is not None:
        return str(cached_name)

    bot_name = async_to_sync(_fetch_bot_username)()

    # Cache for 24 hours
    cache.set(cache_key, bot_name, timeout=86400)

    return bot_name
