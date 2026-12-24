"""Keep ``common.safe_http`` requests inside the test run.

Celery runs eagerly in tests, so any test can reach a webhook delivery. The autouse fixture in ``src/conftest.py``
uses :func:`block_outbound` for every test. A test that fakes ``safe_request``, or both ``_resolve`` and
``_network_backend``, patches on top of the block and is not affected.
"""

import contextlib
import typing as t

import httpcore
import pytest
import structlog

from common import safe_http

logger = structlog.get_logger(__name__)


class OutboundBlockedError(RuntimeError):
    """A test tried an outbound request.

    Not a ``SafeHTTPError``, ``OSError`` or ``httpcore`` error, so ``safe_http`` and the delivery engine cannot
    turn it into a retry or a normal failure.
    """


class _BlockedBackend(httpcore.NetworkBackend):
    def __init__(self, block: t.Callable[[str], t.NoReturn]) -> None:
        self._block = block

    def connect_tcp(self, *args: t.Any, **kwargs: t.Any) -> httpcore.NetworkStream:
        self._block("connect")


@contextlib.contextmanager
def block_outbound(monkeypatch: pytest.MonkeyPatch, test_id: str) -> t.Iterator[list[str]]:
    """Block DNS lookups and connections, and fail on exit if the code tried either one.

    Args:
        monkeypatch: Undoes the patches. The caller's test must share this undo stack.
        test_id: The test to name in the messages. No URL, host or credential is ever added.

    Yields:
        The blocked stages (``resolve`` or ``connect``). A test of the block itself clears the list.
    """
    attempts: list[str] = []
    how_to_fake = "Fake safe_request, or common.safe_http._resolve and _network_backend."

    def block(stage: str) -> t.NoReturn:
        attempts.append(stage)
        logger.error("test_outbound_request_blocked", test=test_id, stage=stage)
        raise OutboundBlockedError(f"Outbound request blocked in {test_id}. {how_to_fake}")

    monkeypatch.setattr(safe_http, "_resolve", lambda host, port: block("resolve"))
    monkeypatch.setattr(safe_http, "_network_backend", lambda: _BlockedBackend(block))
    yield attempts
    if attempts:
        pytest.fail(f"{test_id} tried {len(attempts)} outbound request(s), all blocked. {how_to_fake}", pytrace=False)
