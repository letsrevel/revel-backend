# src/telegram/tests/test_bot.py
import typing as t

import pytest
from aiogram.fsm.storage.redis import RedisStorage

from telegram.bot import _get_redis_storage


class TestRedisStorage:
    def test_fsm_keys_get_a_ttl(self, settings: t.Any) -> None:
        """FSM state/data keys must expire.

        Redis runs with ``maxmemory-policy volatile-lru``, which can only evict keys that
        carry a TTL; TTL-less FSM keys would accumulate forever and eventually wedge Redis.
        """
        settings.AIOGRAM_FSM_TTL_SECONDS = 3600

        storage = _get_redis_storage()

        assert isinstance(storage, RedisStorage)
        assert storage.state_ttl == 3600
        assert storage.data_ttl == 3600


@pytest.mark.asyncio
async def test_heartbeat_logs_one_info_line_per_interval() -> None:
    """The Loki absence rule TelegramBotNoHeartbeat depends on this exact event name."""
    import asyncio

    from structlog.testing import capture_logs

    from telegram.bot import heartbeat

    with capture_logs() as logs:
        task = asyncio.create_task(heartbeat(interval=0.01))
        try:
            async with asyncio.timeout(5):  # generous bound: a slow runner must not fail a correct heartbeat
                while sum(log["event"] == "telegram_bot_heartbeat" for log in logs) < 2:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
    beats = [log for log in logs if log["event"] == "telegram_bot_heartbeat"]
    assert len(beats) >= 2
    assert all(log["log_level"] == "info" for log in beats)
