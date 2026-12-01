"""reboot_check counts queued tasks on the default queue and on the webhooks queue (#1679)."""

import typing as t

import pytest
import redis
from django.test import override_settings

from common.management.commands.reboot_check import Command


class _FakeRedis:
    def __init__(self, lengths: dict[str, int]) -> None:
        self.lengths = lengths
        self.asked: list[str] = []

    def llen(self, name: str) -> int:
        self.asked.append(name)
        return self.lengths.get(name, 0)


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    fake = _FakeRedis({"celery": 2, "webhooks": 3})
    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(lambda *_a, **_k: fake))
    return fake


@override_settings(WEBHOOKS_QUEUE="webhooks")
def test_queue_depth_includes_webhooks_queue(fake_redis: _FakeRedis) -> None:
    assert Command()._get_queue_depth() == 5
    assert fake_redis.asked == ["celery", "webhooks"]


@override_settings(WEBHOOKS_QUEUE="celery")
def test_queue_depth_counts_shared_queue_once(fake_redis: _FakeRedis) -> None:
    assert Command()._get_queue_depth() == 2
    assert fake_redis.asked == ["celery"]


def test_queue_depth_unknown_when_redis_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: t.Any, **_k: t.Any) -> t.Any:
        raise redis.ConnectionError("down")

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(boom))
    assert Command()._get_queue_depth() is None
