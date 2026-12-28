"""A person who presses a button in the Telegram chat: the update goes through the real dispatcher."""

import datetime
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update
from aiogram.types import User as AiogramUser
from asgiref.sync import async_to_sync
from django.test import TestCase

from accounts.models import RevelUser
from telegram.bot import get_dispatcher
from telegram.models import TelegramUser

_CHAT = Chat(id=54321, type="private")


def link_telegram(user: RevelUser, telegram_id: int = 4242) -> None:
    """Link the account of ``user`` to a Telegram account."""
    TelegramUser.objects.update_or_create(user=user, defaults={"telegram_id": telegram_id})


def detach_routers(dispatcher: Dispatcher) -> None:
    """Free the routers for the next dispatcher: they are module-level and take one parent only."""
    for router in dispatcher.sub_routers:
        router._parent_router = None
    dispatcher.sub_routers.clear()


async def _feed(dispatcher: Dispatcher, update: Update) -> list[str]:
    with patch.object(Bot, "__call__", new_callable=AsyncMock) as sent:
        await dispatcher.feed_update(Bot(token="123456:AAHtest-token-value"), update)
    methods = [arg for call in sent.await_args_list for arg in call.args]
    return [method.text for method in methods if isinstance(method, SendMessage)]


def press(user: RevelUser, data: str) -> list[str]:
    """``user`` presses the button that carries ``data``; return the texts that the bot sent.

    ``async_to_sync`` keeps the handlers on this thread and its database connection, so the test needs no real commit.
    """
    telegram_id = TelegramUser.objects.get(user=user).telegram_id
    sender = AiogramUser(id=telegram_id, is_bot=False, first_name=user.first_name)
    now = datetime.datetime.now(tz=datetime.UTC)
    message = Message(message_id=1, date=now, chat=_CHAT, text="menu")
    query = CallbackQuery(id="1", from_user=sender, chat_instance="1", message=message, data=data)
    dispatcher = get_dispatcher(MemoryStorage())
    try:
        with TestCase.captureOnCommitCallbacks(execute=True):
            return async_to_sync(_feed)(dispatcher, Update(update_id=1, callback_query=query))
    finally:
        detach_routers(dispatcher)
