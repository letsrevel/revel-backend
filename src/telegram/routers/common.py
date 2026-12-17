# src/telegram/handlers/common.py

import re
import typing as t
from html import escape

import structlog
from aiogram import F, Router
from aiogram.filters import (
    Command,
    CommandStart,
)
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from asgiref.sync import sync_to_async

from accounts.models import RevelUser
from common.models import Legal, SiteSettings
from telegram import keyboards
from telegram.middleware import AuthorizationMiddleware
from telegram.models import AccountOTP, TelegramUser

logger = structlog.get_logger(__name__)
router = Router()

# Register middleware at router level to access handler flags (e.g. requires_linked_user on /unsubscribe).
# Unflagged handlers pass straight through.
router.message.middleware(AuthorizationMiddleware())
router.callback_query.middleware(AuthorizationMiddleware())


@router.message(CommandStart())
async def handle_start(message: Message, tg_user: TelegramUser, state: FSMContext) -> None:
    """Handles the /start command."""
    await state.clear()  # Clear any previous state

    logger.info("telegram_user_started_bot", telegram_id=tg_user.telegram_id)

    base_url = str((await sync_to_async(SiteSettings.get_solo)()).frontend_base_url).rstrip("/")
    consent = (
        f"By using this bot, you agree to our Terms and Conditions and Privacy Policy.\n"
        f"- {base_url}/legal/terms\n"
        f"- {base_url}/legal/privacy"
    )

    # Check if account is linked
    if tg_user.user_id:
        user = tg_user.user
        assert user is not None  # user_id is set, so user must exist
        await message.answer(
            f"Welcome back, {escape(user.display_name)}!\n\nI am your Revel companion.\n\n{consent}",
            # Clears the legacy reply keyboard that older clients still have persisted.
            reply_markup=keyboards.remove_keyboard,
        )
    else:
        await message.answer(
            f"Welcome to Revel!\n\nTo get started, link your Revel account using the /connect command.\n\n{consent}",
            reply_markup=keyboards.remove_keyboard,
        )

    # Re-activate the user if they were deactivated or previously blocked the bot
    # (already handled in TelegramUserMiddleware)


@router.message(F.text == "🔙 Cancel")
@router.message(Command("cancel"))  # Add Command filter for /cancel
async def handle_cancel(message: Message, state: FSMContext) -> None:
    """Handles the generic 'Cancel' button press or /cancel command."""
    current_state = await state.get_state()
    if current_state is not None:
        await state.clear()
        await message.reply("Action cancelled.", reply_markup=keyboards.remove_keyboard)
    else:
        await message.reply("Nothing to cancel.", reply_markup=keyboards.remove_keyboard)


_ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "s", "strike", "del", "span", "code", "pre", "a"}

_TG_SPOILER_CLASS = "tg-spoiler"

_TAG_RE = re.compile(r"</?(\w+)([^>]*)>")


def sanitize_text(raw_html: str) -> str:
    """Sanitize a text to make it telegram-HTML compatible."""

    def _sanitize_tag(match: t.Any) -> str:
        tag = match.group(1)
        attrs = match.group(2)

        if tag not in _ALLOWED_TAGS:
            return ""  # Strip tag entirely

        if tag == "span":
            if f'class="{_TG_SPOILER_CLASS}"' not in attrs and f"class='{_TG_SPOILER_CLASS}'" not in attrs:
                return ""  # Only allow span if it’s a spoiler
        return t.cast(str, match.group(0))  # Safe, keep tag as-is

    return _TAG_RE.sub(_sanitize_tag, raw_html)


@router.message(Command("toc"))
async def handle_toc(message: Message, tg_user: TelegramUser) -> None:
    """Handles the /toc command to display Terms and Conditions."""
    logger.info("telegram_user_requested_toc", telegram_id=tg_user.telegram_id)
    legal = await sync_to_async(Legal.get_solo)()
    toc = legal.terms_and_conditions or "Terms and Conditions are not available at the moment."
    sanitized_text = sanitize_text(toc)
    await message.answer(sanitized_text, parse_mode="HTML")


@router.message(Command("privacy"))
async def handle_privacy(message: Message, tg_user: TelegramUser) -> None:
    """Handles the /privacy command to display Privacy Policy."""
    logger.info("telegram_user_requested_privacy_policy", telegram_id=tg_user.telegram_id)
    legal = await sync_to_async(Legal.get_solo)()
    privacy = legal.privacy_policy or "Privacy Policy is not available at the moment."
    sanitized_text = sanitize_text(privacy)

    await message.answer(sanitized_text, parse_mode="HTML")


@router.message(Command("connect"))
async def handle_connect(message: Message, tg_user: TelegramUser) -> None:
    """Handles the /connect command to generate OTP for account linking."""
    logger.info("telegram_user_requested_account_linking", telegram_id=tg_user.telegram_id)

    # The code links whoever redeems it, so never post it where other chat members can read it.
    if message.chat.type != "private":
        await message.answer("Please send /connect in a private chat with me.")
        return

    # Check if already linked
    if tg_user.user_id:
        await message.answer("Your account is already linked!")
        return

    # Create or refresh OTP
    try:
        otp = await AccountOTP.objects.aget(tg_user=tg_user)
        if otp.is_expired() or otp.used_at is not None:
            await otp.adelete()
            raise AccountOTP.DoesNotExist
    except AccountOTP.DoesNotExist:
        otp = await AccountOTP.objects.acreate(tg_user=tg_user)

    formatted_otp = " ".join(otp.otp[i : i + 3] for i in range(0, 9, 3))
    await message.answer(
        f"Here is your account linking code. Tap to copy:\n\n"
        f"<code>{formatted_otp}</code>\n\n"
        f"Enter this code in the Revel app to link your accounts.",
        parse_mode="HTML",
    )


@router.message(Command("unsubscribe"), flags={"requires_linked_user": True})
async def handle_unsubscribe(message: Message, tg_user: TelegramUser, user: RevelUser) -> None:
    """Handles the /unsubscribe command to turn off all Telegram notifications."""
    logger.info("telegram_user_requested_unsubscribe", telegram_id=tg_user.telegram_id)

    # Get or create notification preferences and disable telegram channel
    from notifications.enums import DeliveryChannel
    from notifications.service.preferences import create_default_preferences

    prefs, _ = await sync_to_async(create_default_preferences)(user)

    if prefs.disable_channel(DeliveryChannel.TELEGRAM):
        await prefs.asave(update_fields=["enabled_channels", "notification_type_settings", "updated_at"])
    logger.info("telegram_user_disabled_notifications", telegram_id=tg_user.telegram_id)
    await message.answer(
        "✅ You have been unsubscribed from all Telegram notifications.\n\n"
        "You will no longer receive notification messages from Revel on Telegram.\n\n"
        "To re-enable notifications, update your settings in the Revel app."
    )
