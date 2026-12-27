"""One block for every call that leaves the process.

:func:`outside_world` fakes the services that the flows use. Every other connection fails the test, also when the
product code catches the error.
"""

import contextlib
import dataclasses
import json
import socket
import threading
import typing as t
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import stripe
from django.db import connection

from common import safe_http
from events.tests.payment_step_helpers import FakeStripe, fake_stripe

_VIES_HOST = "ec.europa.eu"
_RATES_HOST = "api.frankfurter.dev"


class NotFakedError(RuntimeError):
    """A test tried a connection that nothing fakes. Not an ``OSError``, so no client turns it into a retry."""


@dataclasses.dataclass
class Webhook:
    """One webhook request that would have left."""

    url: str
    body: str


@dataclasses.dataclass
class Outside:
    """The fakes, and what the code sent to them."""

    stripe: FakeStripe
    subscription_cancel: MagicMock
    webhooks: list[Webhook] = dataclasses.field(default_factory=list)
    blocked: list[str] = dataclasses.field(default_factory=list)


def _answer(url: str, payload: dict[str, t.Any]) -> httpx.Response:
    return httpx.Response(200, json=payload, request=httpx.Request("GET", url))


@contextlib.contextmanager
def _no_connections(blocked: list[str]) -> Iterator[None]:
    """Refuse every Python socket.

    The database driver connects in C, but it looks up the host name in Python: that one lookup is allowed. A test with
    real commits opens new database connections.
    """
    look_up = socket.getaddrinfo
    database_host = connection.settings_dict["HOST"]

    def refuse(*args: t.Any, **kwargs: t.Any) -> t.NoReturn:
        target = str(next((arg for arg in args if isinstance(arg, (str, tuple))), "unknown"))
        # The trace exporter sends in its own thread, on its own schedule: refused too, but not a call of the test.
        if not threading.current_thread().name.startswith("Otel"):
            blocked.append(target)
        raise NotFakedError(f"A call to {target} is not faked. Add a fake to api/tests/helpers/outside.py.")

    def look_up_database_only(host: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        return look_up(host, *args, **kwargs) if host == database_host else refuse(host)

    with (
        patch.object(socket, "getaddrinfo", look_up_database_only),
        patch.object(socket.socket, "connect", refuse),
        patch.object(socket.socket, "connect_ex", refuse),
    ):
        yield


@contextlib.contextmanager
def outside_world(settings: t.Any, media_root: t.Any) -> Iterator[Outside]:
    """Fake Stripe, VIES, exchange rates, webhook receivers and invoice PDFs; refuse every other connection.

    Turnstile is switched off, as in an installation without its keys, and so are the rate limits: one test asks for
    several exports. ``media_root`` receives the stored files.
    """
    settings.MEDIA_ROOT = str(media_root)
    settings.TURNSTILE_SITE_KEY = settings.TURNSTILE_SECRET_KEY = ""
    settings.DISABLE_THROTTLING = True
    blocked: list[str] = []
    webhooks: list[Webhook] = []

    def http_call(url: str, **kwargs: t.Any) -> httpx.Response:
        host = httpx.URL(url).host
        if host == _VIES_HOST:
            return _answer(url, {"valid": True, "name": "", "address": "", "requestIdentifier": "test"})
        if host == _RATES_HOST:
            return _answer(url, {"date": "2026-01-02", "base": "EUR", "rates": {"USD": 1.1, "GBP": 0.85, "CHF": 0.95}})
        blocked.append(host)
        raise NotFakedError(f"A call to {host} is not faked. Add a fake to api/tests/helpers/outside.py.")

    def deliver(method: str, url: str, **kwargs: t.Any) -> safe_http.SafeResponse:
        content = kwargs.get("content") or b""
        body = content.decode() if isinstance(content, bytes) else str(content)
        webhooks.append(Webhook(url=url, body=body or json.dumps(kwargs.get("json"))))
        target = safe_http.ResolvedTarget(scheme="https", host="receiver.example.com", port=443, addresses=("1.1.1.1",))
        return safe_http.SafeResponse(
            status_code=204, headers=httpx.Headers(), body=b"", truncated=False, target=target
        )

    with (
        _no_connections(blocked),
        fake_stripe() as payments,
        patch("stripe.Subscription.cancel") as cancel,
        patch("stripe.Customer.create", return_value=SimpleNamespace(id="cus_test")),
        patch.object(stripe.PaymentIntent, "retrieve", side_effect=lambda pk, **kw: {"id": pk, "latest_charge": None}),
        patch.object(httpx, "get", http_call),
        patch.object(httpx, "post", http_call),
        patch("webhooks.service.delivery.safe_request", deliver),
        patch("webhooks.service.test_send.safe_request", deliver),
        patch("common.service.invoice_utils.HTML") as html,
    ):
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield Outside(stripe=payments, subscription_cancel=cancel, webhooks=webhooks, blocked=blocked)
    if blocked:
        pytest.fail(f"Outside calls that nothing fakes: {sorted(set(blocked))}", pytrace=False)
