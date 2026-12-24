"""The test run keeps ``safe_http`` requests inside the process (see ``common/tests/outbound_block.py``)."""

import socket
import typing as t

import httpcore
import pytest
from decouple import config

from common import safe_http
from common.tests.outbound_block import OutboundBlockedError, block_outbound
from webhooks.models import Destination
from webhooks.service.test_send import send_test

URL = "https://discord.com/api/webhooks/1/fake-token"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Second net: if the block is missing, these tests fail here instead of using the network."""

    def real_network(*args: t.Any, **kwargs: t.Any) -> t.NoReturn:
        raise AssertionError("real network reached")

    monkeypatch.setattr(socket, "getaddrinfo", real_network)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", real_network)


def _destination() -> Destination:
    destination = Destination(
        scope=Destination.Scope.OPERATOR, provider=Destination.Provider.DISCORD, name="fake", event_types=[]
    )
    destination.set_credentials({"url": URL, "thread_id": None})
    return destination


@pytest.mark.django_db
def test_lookup_is_blocked(blocked_outbound: list[str]) -> None:
    with pytest.raises(OutboundBlockedError):
        send_test(_destination())

    assert blocked_outbound == ["resolve"]
    blocked_outbound.clear()


@pytest.mark.django_db
def test_connection_is_blocked(blocked_outbound: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safe_http, "_resolve", lambda host, port: [PUBLIC_IP])

    with pytest.raises(OutboundBlockedError):
        send_test(_destination())

    assert blocked_outbound == ["connect"]
    blocked_outbound.clear()


def test_swallowed_block_still_fails_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(pytest.fail.Exception) as failure:
        with monkeypatch.context() as patch, block_outbound(patch, "some::test"):
            try:
                safe_http.safe_request("POST", URL)
            except Exception:  # The code under test swallows everything.
                pass

    assert "some::test" in str(failure.value)
    assert "discord" not in str(failure.value)
    assert "fake-token" not in str(failure.value)


@pytest.mark.django_db
def test_no_operator_destination_comes_from_the_local_environment() -> None:
    for name in ("PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY", "DISCORD_ADMIN_WEBHOOK_URL"):
        assert config(name, default=None) == ""
    assert not Destination.objects.filter(scope=Destination.Scope.OPERATOR).exists()
