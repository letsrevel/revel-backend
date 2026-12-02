"""Tests for the Pushover provider."""

import typing as t
import uuid
from urllib.parse import parse_qs

import httpx
import pytest

from common import safe_http
from webhooks.providers import pushover
from webhooks.providers.pushover import PushoverProvider, validate_pushover_credentials
from webhooks.providers.registry import get_provider
from webhooks.types import InvalidCredentialsError, Outcome, RenderedItem

TOKEN = "a" * 30
USER = "u" * 26 + "WXYZ"
CREDS: dict[str, t.Any] = {"app_token": TOKEN, "user_key": USER, "priority": 0}
provider = PushoverProvider()


def _form(body: bytes) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(body.decode()).items()}


def _item(title: str = "T", **kwargs: t.Any) -> tuple[uuid.UUID, RenderedItem]:
    return uuid.uuid4(), RenderedItem(title=title, description=kwargs.pop("description", "d"), **kwargs)


def test_validate_ok_defaults_priority() -> None:
    assert provider.validate_credentials({"app_token": TOKEN, "user_key": USER}) == CREDS


@pytest.mark.parametrize("priority", [-2, -1, 0, 1])
def test_priority_ok(priority: int) -> None:
    assert provider.validate_credentials({**CREDS, "priority": priority})["priority"] == priority


@pytest.mark.parametrize("priority", [2, -3, True, "0", 0.5, None])
def test_priority_rejected(priority: t.Any) -> None:
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials({**CREDS, "priority": priority})


@pytest.mark.parametrize("field", ["app_token", "user_key"])
@pytest.mark.parametrize("value", ["short", "a" * 31, "a" * 29 + "-", 5, None, "a" * 29 + "\n"])
def test_token_rejected_without_leak(field: str, value: t.Any) -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        provider.validate_credentials({**CREDS, field: value})
    assert str(value) not in str(exc.value) or value in ("short", None, 5)
    assert TOKEN not in str(exc.value) and USER not in str(exc.value)


def test_target_hint_and_registry() -> None:
    hint = provider.target_hint(CREDS)
    assert hint == "pushover …WXYZ" and len(hint) <= 64
    assert USER not in hint
    assert get_provider("pushover").max_items_per_claim == 20


def test_single_item_request() -> None:
    d, item = _item("T" * 300, description="body", fields=(("a", "1"), ("b", "2")), url="https://x.test/e")
    (req,) = provider.build_requests({**CREDS, "priority": -1}, [(d, item)])
    form = _form(req.body)
    assert req.url == "https://api.pushover.net/1/messages.json" and req.delivery_ids == (d,)
    assert req.allowed_hosts == {"api.pushover.net"}
    assert dict(req.headers) == {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Revel-Webhooks/1"}
    assert len(form["title"]) == 250
    assert form["message"] == "body\na: 1\nb: 2"
    assert form["url"] == "https://x.test/e" and form["priority"] == "-1"
    assert form["token"] == TOKEN and form["user"] == USER


def test_single_item_url_too_long_dropped_and_empty_message_uses_title() -> None:
    _, item = _item("Hello", description="", url="https://x.test/" + "a" * 600)
    (req,) = provider.build_requests(CREDS, [(uuid.uuid4(), item)])
    form = _form(req.body)
    assert "url" not in form and form["message"] == "Hello"


def test_single_message_cap() -> None:
    (req,) = provider.build_requests(CREDS, [_item(description="x" * 5000)])
    msg = _form(req.body)["message"]
    assert len(msg) == 1024 and msg.endswith("…")


def test_multi_items_one_request() -> None:
    items = [_item(f"event {i}") for i in range(3)]
    (req,) = provider.build_requests(CREDS, items)
    form = _form(req.body)
    assert form["title"] == "3 Revel events"
    assert form["message"] == "• event 0\n• event 1\n• event 2"
    assert req.delivery_ids == tuple(d for d, _ in items)
    assert provider.build_requests(CREDS, []) == []


def test_multi_items_message_cap_with_more() -> None:
    items = [_item("x" * 190) for _ in range(20)]
    (req,) = provider.build_requests(CREDS, items)
    msg = _form(req.body)["message"]
    assert len(msg) <= 1024 and msg.splitlines()[-1].startswith("… and ")
    kept = msg.count("•")
    assert msg.endswith(f"… and {20 - kept} more")
    assert len(req.delivery_ids) == 20


@pytest.mark.parametrize(
    ("status", "body", "outcome"),
    [
        (200, b"", Outcome.SUCCESS),
        (400, b'{"token":"invalid"}', Outcome.GONE),
        (400, b'{"user":"invalid"}', Outcome.GONE),
        (400, b'{"message":"invalid"}', Outcome.PERMANENT),
        (400, b"nope", Outcome.PERMANENT),
        (400, b"[1]", Outcome.PERMANENT),
        (401, b"", Outcome.PERMANENT),
        (500, b"", Outcome.RETRY),
    ],
)
def test_classify(status: int, body: bytes, outcome: Outcome) -> None:
    assert provider.classify(status, httpx.Headers(), body).outcome == outcome


def test_classify_429() -> None:
    got = provider.classify(429, httpx.Headers({"Retry-After": "30"}), b"")
    assert (got.outcome, got.retry_after) == (Outcome.RATE_LIMITED, 30.0)
    assert provider.classify(429, httpx.Headers(), b"").retry_after is None


def test_classify_429_uses_app_reset_when_retry_after_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webhooks.providers.pushover.time.time", lambda: 1_000_000.0)
    future = httpx.Headers({"X-Limit-App-Reset": "1000090"})
    assert provider.classify(429, future, b"").retry_after == 90.0
    both = httpx.Headers({"Retry-After": "30", "X-Limit-App-Reset": "1000090"})
    assert provider.classify(429, both, b"").retry_after == 30.0


@pytest.mark.parametrize("value", ["999999", "1000000", "soon", "", "1e9", "9" * 400])
def test_classify_429_ignores_a_past_or_bad_app_reset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr("webhooks.providers.pushover.time.time", lambda: 1_000_000.0)
    assert provider.classify(429, httpx.Headers({"X-Limit-App-Reset": value}), b"").retry_after is None


def test_request_repr_hides_the_tokens() -> None:
    request = provider.build_requests(CREDS, [_item()])[0]
    assert TOKEN not in repr(request) and USER not in repr(request)


def _fake(status: int, body: bytes, calls: list[dict[str, t.Any]]) -> t.Callable[..., safe_http.SafeResponse]:
    def fake(method: str, url: str, **kwargs: t.Any) -> safe_http.SafeResponse:
        calls.append({"method": method, "url": url, **kwargs})
        return safe_http.SafeResponse(status, httpx.Headers(), body, False, t.cast(t.Any, None))

    return fake


def test_validate_remote_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, t.Any]] = []
    monkeypatch.setattr(pushover, "safe_request", _fake(200, b'{"status":1}', calls))
    validate_pushover_credentials(CREDS)
    (call,) = calls
    assert call["url"] == "https://api.pushover.net/1/users/validate.json"
    assert call["allowed_hosts"] == {"api.pushover.net"}
    assert _form(call["content"]) == {"token": TOKEN, "user": USER}


@pytest.mark.parametrize(
    ("status", "body"), [(200, b'{"status":0}'), (400, b'{"status":1}'), (200, b"junk"), (200, b"[]"), (500, b"")]
)
def test_validate_remote_rejected(monkeypatch: pytest.MonkeyPatch, status: int, body: bytes) -> None:
    monkeypatch.setattr(pushover, "safe_request", _fake(status, body, []))
    with pytest.raises(InvalidCredentialsError) as exc:
        validate_pushover_credentials(CREDS)
    assert str(exc.value) == "Pushover rejected the credentials"


def test_validate_remote_propagates_safe_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: t.Any, **k: t.Any) -> t.NoReturn:
        raise safe_http.SafeTimeoutError("t")

    monkeypatch.setattr(pushover, "safe_request", boom)
    with pytest.raises(safe_http.SafeTimeoutError):
        validate_pushover_credentials(CREDS)
