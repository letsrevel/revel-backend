"""Tests for ``common.safe_http``. A fake resolver and a fake network backend are used: no real network."""

import gzip
import re
import socket
import typing as t

import httpcore
import pytest

from common import safe_http
from common.safe_http import (
    BlockedTargetError,
    RedirectError,
    SafeNetworkError,
    SafeTimeoutError,
    resolve_target,
    safe_request,
)
from common.tests.fake_http import FakeBackend, http_response

PUBLIC_IP = "93.184.216.34"
URL = "https://example.test/a/b.png?x=1"


class Env:
    """The patched resolver and backend for one test."""

    def __init__(self, backend: FakeBackend, resolver_calls: list[tuple[str, int]]) -> None:
        self.backend = backend
        self.resolver_calls = resolver_calls


@pytest.fixture
def make_env(monkeypatch: pytest.MonkeyPatch) -> t.Callable[..., Env]:
    def factory(
        *chunks: bytes,
        addresses: list[str] | None = None,
        on_read: t.Callable[[], None] | None = None,
        connect_error: Exception | None = None,
    ) -> Env:
        calls: list[tuple[str, int]] = []
        answer = [PUBLIC_IP] if addresses is None else addresses

        def resolve(host: str, port: int) -> list[str]:
            calls.append((host, port))
            return answer

        backend = FakeBackend(chunks or [http_response(200, b"ok")], on_read=on_read, connect_error=connect_error)
        monkeypatch.setattr(safe_http, "_resolve", resolve)
        monkeypatch.setattr(safe_http, "_network_backend", lambda: backend)
        return Env(backend, calls)

    return factory


# --- address policy ---------------------------------------------------------------------------------------

BLOCKED = [
    "127.0.0.1",
    "::1",
    "10.0.0.5",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "fe80::1",
    "fd00:ec2::254",
    "100.64.0.1",
    "0.0.0.0",
    "::ffff:10.0.0.5",
    "::ffff:93.184.216.34",
    "64:ff9b::a00:5",
    "2002:a00:5::1",
    "::10.0.0.5",
    "224.0.0.1",
    "ff02::1",
    "fec0::1",
    "192.88.99.1",
    "fc00::1",
]


@pytest.mark.parametrize("address", BLOCKED)
def test_blocked_addresses_refused_before_any_connection(make_env: t.Callable[..., Env], address: str) -> None:
    env = make_env(addresses=[address])
    with pytest.raises(BlockedTargetError):
        safe_request("GET", URL)
    assert env.backend.dialed == []


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "::ffff:10.0.0.5", "fe80::1"])
def test_literal_blocked_address_never_resolves(make_env: t.Callable[..., Env], address: str) -> None:
    env = make_env()
    with pytest.raises(BlockedTargetError):
        safe_request("GET", f"https://[{address}]/" if ":" in address else f"https://{address}/")
    assert env.resolver_calls == []
    assert env.backend.dialed == []


def test_mixed_public_and_private_answer_is_refused(make_env: t.Callable[..., Env]) -> None:
    env = make_env(addresses=[PUBLIC_IP, "10.0.0.5"])
    with pytest.raises(BlockedTargetError):
        safe_request("GET", URL)
    assert env.backend.dialed == []


@pytest.mark.parametrize("answer", [[], "gaierror"])
def test_unresolvable_host_is_blocked(monkeypatch: pytest.MonkeyPatch, answer: t.Any) -> None:
    def resolve(host: str, port: int) -> list[str]:
        if answer == "gaierror":
            raise socket.gaierror("nope")
        return t.cast(list[str], answer)

    monkeypatch.setattr(safe_http, "_resolve", resolve)
    with pytest.raises(BlockedTargetError):
        safe_request("GET", URL)


def test_allow_private_lets_private_through_but_not_metadata(make_env: t.Callable[..., Env]) -> None:
    env = make_env(addresses=["10.0.0.5"])
    response = safe_request("GET", "http://internal.test:8080/x", allow_private=True)
    assert response.status_code == 200
    assert env.backend.dialed == [("10.0.0.5", 8080)]

    env = make_env(addresses=["169.254.169.254"])
    with pytest.raises(BlockedTargetError):
        safe_request("GET", "http://internal.test/x", allow_private=True)
    assert env.backend.dialed == []


# --- URL rules (all before any DNS or network) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "kwargs"),
    [
        ("http://example.test/", {}),
        ("ftp://example.test/", {}),
        ("https://user:pw@example.test/", {}),
        ("https://example.test/", {"allowed_hosts": ["other.test"]}),
        ("https://example.test/a", {"path_pattern": re.compile(r"/hooks/[a-z]+")}),
        ("not a url", {}),
    ],
)
def test_url_rules_refused_with_no_resolver_call(
    make_env: t.Callable[..., Env], url: str, kwargs: dict[str, t.Any]
) -> None:
    env = make_env()
    with pytest.raises(BlockedTargetError):
        safe_request("GET", url, **kwargs)
    assert env.resolver_calls == []
    assert env.backend.dialed == []


def test_allowlist_and_path_pattern_accept_matching_url(make_env: t.Callable[..., Env]) -> None:
    make_env()
    response = safe_request(
        "GET",
        "https://Example.test/hooks/abc?token=1",
        allowed_hosts=["example.test"],
        path_pattern=re.compile(r"/hooks/[a-z]+"),
    )
    assert response.status_code == 200


def test_resolve_target_exposes_vetted_target(make_env: t.Callable[..., Env]) -> None:
    env = make_env()
    target = resolve_target("https://Example.test:8443/x")
    assert (target.scheme, target.host, target.port, target.address) == ("https", "example.test", 8443, PUBLIC_IP)
    assert env.resolver_calls == [("example.test", 8443)]
    with pytest.raises(BlockedTargetError):
        resolve_target("https://[::1]/")


# --- pinning ----------------------------------------------------------------------------------------------


def test_connection_goes_to_vetted_ip_with_hostname_for_sni_and_host(make_env: t.Callable[..., Env]) -> None:
    env = make_env()
    response = safe_request("GET", URL)
    assert env.backend.dialed == [(PUBLIC_IP, 443)]
    assert env.backend.streams[0].server_hostname == "example.test"
    assert env.backend.hosts == ["example.test"]
    assert env.backend.request_lines == ["GET /a/b.png?x=1 HTTP/1.1"]
    assert b"Connection: close" in env.backend.raw_requests[0]
    assert b"Accept-Encoding: identity" in env.backend.raw_requests[0]
    assert env.resolver_calls == [("example.test", 443)]
    assert response.target.address == PUBLIC_IP
    assert response.body == b"ok"


def test_pinned_backend_refuses_other_host() -> None:
    target = safe_http.ResolvedTarget(scheme="https", host="example.test", port=443, address=PUBLIC_IP)
    backend = safe_http._PinnedBackend(target, deadline=1e12)
    with pytest.raises(BlockedTargetError):
        backend.connect_tcp("evil.test", 443)


def test_env_proxies_are_ignored(make_env: t.Callable[..., Env], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    env = make_env()
    safe_request("GET", URL)
    assert env.backend.dialed == [(PUBLIC_IP, 443)]


# --- redirects, size, encoding ----------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 307])
def test_redirect_is_not_followed(make_env: t.Callable[..., Env], status: int) -> None:
    env = make_env(http_response(status, b"SECRET-BODY", {"Location": "http://169.254.169.254/"}))
    with pytest.raises(RedirectError) as exc_info:
        safe_request("GET", URL)
    assert exc_info.value.status_code == status
    assert "SECRET-BODY" not in str(exc_info.value)
    assert len(env.backend.dialed) == 1
    assert len(env.backend.streams) == 1


def test_body_over_cap_is_truncated_and_flagged(make_env: t.Callable[..., Env]) -> None:
    head = http_response(200, b"x" * 100)
    env = make_env(head[:-60], head[-60:])
    response = safe_request("GET", URL, max_bytes=10)
    assert env.backend.dialed
    assert response.body == b"x" * 10
    assert response.truncated is True


def test_body_exactly_at_cap_is_not_truncated(make_env: t.Callable[..., Env]) -> None:
    make_env(http_response(200, b"x" * 10))
    response = safe_request("GET", URL, max_bytes=10)
    assert response.body == b"x" * 10
    assert response.truncated is False


def test_compressed_body_is_returned_raw(make_env: t.Callable[..., Env]) -> None:
    packed = gzip.compress(b"hello")
    make_env(http_response(200, packed, {"Content-Encoding": "gzip"}))
    response = safe_request("GET", URL)
    assert response.body == packed
    assert response.headers["content-encoding"] == "gzip"


# --- time limits and errors -------------------------------------------------------------------------------


def test_slow_drip_hits_total_deadline(make_env: t.Callable[..., Env], monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(safe_http, "_monotonic", lambda: clock[0])

    reads = [0]

    def tick() -> None:
        reads[0] += 1
        clock[0] += 4.0

    # The header never ends: one byte every 4 s, each read under the per-read limit. Only the
    # total deadline inside the stream can stop it (a body-loop check is never reached).
    head = b"HTTP/1.1 200 OK\r\nX-Drip: " + b"a" * 200
    env = make_env(*[head[i : i + 1] for i in range(len(head))], on_read=tick)
    with pytest.raises(SafeTimeoutError):
        safe_request("GET", URL)
    assert env.backend.dialed == [(PUBLIC_IP, 443)]
    assert reads[0] <= 3


def test_connect_timeout_maps_to_safe_timeout(make_env: t.Callable[..., Env]) -> None:
    make_env(connect_error=httpcore.ConnectTimeout("slow"))
    with pytest.raises(SafeTimeoutError):
        safe_request("GET", URL)


def test_connect_error_maps_to_safe_network_error(make_env: t.Callable[..., Env]) -> None:
    make_env(connect_error=httpcore.ConnectError("refused"))
    with pytest.raises(SafeNetworkError):
        safe_request("GET", URL)


def test_garbage_response_maps_to_safe_network_error(make_env: t.Callable[..., Env]) -> None:
    make_env(b"this is not http\r\n\r\n")
    with pytest.raises(SafeNetworkError):
        safe_request("GET", URL)
