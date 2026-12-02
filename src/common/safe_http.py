"""Outbound HTTP for URLs that a user or a remote system controls (SSRF-safe).

Use :func:`safe_request` for a fetch where the target URL is not trusted. Use
:func:`resolve_target` to validate a URL ahead of time (for example at save time) with the same rules.

Guarantees:

* The scheme must be ``https`` (``http`` only with ``allow_private=True``). Userinfo in the URL is refused.
* The host can be limited with ``allowed_hosts`` (exact match) and the path with ``path_pattern``.
* The name is resolved once. Every returned address must pass the address policy, or the request is refused.
* The connection goes to the vetted address. The URL keeps its host name, so the ``Host`` header, TLS SNI
  and the certificate check use the host name. There is no second name lookup.
* Redirects are never followed (a 3xx raises :class:`RedirectError`). Proxy environment variables are ignored.
* The body is read raw (no decompression) and cut at ``max_bytes``. The result says if it was cut. The cap is
  checked after each socket read (at most 64 KB), so at most one read past the cap is received, then dropped.
* Connect (3 s), read (5 s) and total (10 s) time limits apply. The total limit also covers slow headers.

Residual risks:

* Name resolution has no time limit and is outside the total deadline.
* An egress firewall is still recommended as a second layer.
"""

import contextlib
import ipaddress
import re
import socket
import ssl
import time
import typing as t
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass

import httpcore
import httpx

DEFAULT_MAX_BYTES = 16 * 1024
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 5.0
TOTAL_TIMEOUT = 10.0

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_6TO4_RELAY = ipaddress.ip_network("192.88.99.0/24")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")
_METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(a)
    for a in (
        "fd00:ec2::254",  # AWS IPv6
        "100.100.100.200",  # Alibaba Cloud
        "192.0.0.192",  # Oracle Cloud
        "168.63.129.16",  # Azure platform endpoint
        "fd20:ce::254",  # GCP IPv6
    )
)
_FORBIDDEN_CHARS = re.compile(r"[\r\n\0]")
_REFUSED_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "content-length",
        "te",
        "trailer",
        "upgrade",
        "proxy-authorization",
        "proxy-connection",
    }
)
_DEFAULT_PORTS = {"https": 443, "http": 80}


class SafeHTTPError(Exception):
    """Base error. ``str()`` never contains response content."""


class BlockedTargetError(SafeHTTPError):
    """The URL, its host or one of its addresses is refused (before any connection)."""


class UnresolvableHostError(BlockedTargetError):
    """The host did not resolve. Often transient (a DNS timeout), so callers may retry it."""


class RedirectError(SafeHTTPError):
    """The server answered with a 3xx. Redirects are never followed."""

    def __init__(self, status_code: int) -> None:
        """Keep the status code on the error."""
        super().__init__(f"redirect not followed (status {status_code})")
        self.status_code = status_code


class SafeTimeoutError(SafeHTTPError):
    """A connect, read or total time limit ran out."""


class SafeNetworkError(SafeHTTPError):
    """A connect, TLS or protocol error."""


@dataclass(frozen=True)
class ResolvedTarget:
    """A URL that passed the policy, with the vetted addresses (resolver order) that the connection tries."""

    scheme: str
    host: str
    port: int
    addresses: tuple[str, ...]

    @property
    def address(self) -> str:
        """The first vetted address."""
        return self.addresses[0]


@dataclass(frozen=True)
class SafeResponse:
    """The response. ``body`` is raw (not decompressed) and at most ``max_bytes`` long."""

    status_code: int
    headers: httpx.Headers
    body: bytes
    truncated: bool
    target: ResolvedTarget


# --- test seams -------------------------------------------------------------------------------------------


def _resolve(host: str, port: int) -> list[str]:
    """Resolve ``host`` to IP address strings (monkeypatched in tests)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]).split("%", 1)[0] for info in infos]


def _network_backend() -> httpcore.NetworkBackend:
    """The inner network backend that dials the vetted address (monkeypatched in tests)."""
    return httpcore.SyncBackend()


def _monotonic() -> float:
    """The clock for the total deadline (monkeypatched in tests)."""
    return time.monotonic()


# --- address policy ---------------------------------------------------------------------------------------


def _is_allowed_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> bool:
    """Whether ``addr`` may be dialed.

    Never allowed, even with ``allow_private``: link-local and the named cloud metadata addresses (AWS IPv6,
    Alibaba, Oracle, Azure, GCP IPv6), multicast, unspecified, "this network", reserved (240.0.0.0/4 with the
    broadcast address), and the tunnel/translation forms (mapped, translated, NAT64, 6to4, Teredo, IPv4-compatible).
    """
    if (
        addr.is_multicast
        or addr.is_unspecified
        or addr.is_link_local
        or (addr.is_reserved and not addr.is_loopback)  # IPv6 ::1 sits in the reserved ::/8
        or addr in _METADATA_ADDRESSES
    ):
        return False
    if addr in _THIS_NETWORK or addr in _6TO4_RELAY:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        # NAT64 and IPv4-compatible also fall under is_reserved today; keep them explicit because the
        # ipaddress flags for embedded-IPv4 forms have changed between Python versions.
        if addr.ipv4_mapped or addr.sixtofour or addr.teredo or addr.is_site_local:
            return False
        if addr in _NAT64 or addr in _V4_TRANSLATED:
            return False
        if addr in _V4_COMPATIBLE and not addr.is_loopback:
            return False
    if allow_private:
        return addr.is_global or addr.is_private or addr.is_loopback or addr in _CGNAT
    return addr.is_global


def _check_url(
    url: str, *, allow_private: bool, allowed_hosts: Collection[str] | None, path_pattern: re.Pattern[str] | None
) -> tuple[str, str, int]:
    """Apply the URL rules (no DNS). Return ``(scheme, host, port)``."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise BlockedTargetError("invalid URL") from e
    scheme = parsed.scheme
    if scheme != "https" and not (scheme == "http" and allow_private):
        raise BlockedTargetError("scheme not allowed")
    if parsed.userinfo:
        raise BlockedTargetError("userinfo in URL not allowed")
    host = parsed.raw_host.decode("ascii").lower()
    if not host:
        raise BlockedTargetError("missing host")
    if allowed_hosts is not None:
        try:
            names = {host, parsed.host.lower()}  # parsed.host decodes xn-- labels and can fail
        except UnicodeError as e:
            raise BlockedTargetError("invalid host") from e
        if not names & {h.lower() for h in allowed_hosts}:
            raise BlockedTargetError("host not allowed")
    if path_pattern is not None and not path_pattern.fullmatch(parsed.raw_path.decode("ascii").split("?", 1)[0]):
        raise BlockedTargetError("path not allowed")
    return scheme, host, parsed.port or _DEFAULT_PORTS[scheme]


def resolve_target(
    url: str,
    *,
    allow_private: bool = False,
    allowed_hosts: Collection[str] | None = None,
    path_pattern: re.Pattern[str] | None = None,
) -> ResolvedTarget:
    """Check ``url`` against the policy and resolve its host once.

    Port policy stays with the caller; the port is exposed on the result.
    ``path_pattern`` must ``fullmatch`` the raw path (the query is not part of it).

    Raises:
        BlockedTargetError: The URL, the host, the path or any resolved address is refused.
        UnresolvableHostError: The host does not resolve (a ``BlockedTargetError`` subclass).
    """
    scheme, host, port = _check_url(
        url, allow_private=allow_private, allowed_hosts=allowed_hosts, path_pattern=path_pattern
    )
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(a) for a in _resolve(host, port)]
        except OSError as e:
            raise UnresolvableHostError("host does not resolve") from e
        except ValueError as e:  # UnicodeError (bad IDNA name) or a malformed answer: permanent
            raise BlockedTargetError("invalid host") from e
    if not addresses:
        raise UnresolvableHostError("host does not resolve")
    if not all(_is_allowed_address(a, allow_private=allow_private) for a in addresses):
        raise BlockedTargetError("address not allowed")
    return ResolvedTarget(scheme=scheme, host=host, port=port, addresses=tuple(str(a) for a in addresses))


# --- transport --------------------------------------------------------------------------------------------


class _DeadlineStream(httpcore.NetworkStream):
    """Wraps a stream so every operation obeys the total deadline."""

    def __init__(self, inner: httpcore.NetworkStream, deadline: float) -> None:
        self._inner = inner
        self._deadline = deadline

    def _timeout(self, timeout: float | None, error: type[httpcore.TimeoutException]) -> float:
        remaining = self._deadline - _monotonic()
        if remaining <= 0:
            raise error("total deadline exceeded")
        return remaining if timeout is None else min(timeout, remaining)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._timeout(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._timeout(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(ssl_context, server_hostname, self._timeout(timeout, httpcore.ConnectTimeout))
        return _DeadlineStream(inner, self._deadline)

    def get_extra_info(self, info: str) -> t.Any:
        return self._inner.get_extra_info(info)


class _PinnedBackend(httpcore.NetworkBackend):
    """Dials the vetted address when httpcore asks for the (only expected) host name."""

    def __init__(self, target: ResolvedTarget, deadline: float) -> None:
        self._target = target
        self._deadline = deadline

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        if host.lower() != self._target.host or port != self._target.port:
            raise BlockedTargetError("unexpected connection target")
        last_error: Exception | None = None
        for address in self._target.addresses:
            remaining = self._deadline - _monotonic()
            if remaining <= 0:
                raise httpcore.ConnectTimeout("total deadline exceeded")
            try:
                stream = _network_backend().connect_tcp(
                    address,
                    port,
                    timeout=remaining if timeout is None else min(timeout, remaining),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last_error = e
                continue
            return _DeadlineStream(stream, self._deadline)
        assert last_error is not None  # the target always has at least one address
        raise last_error


@contextlib.contextmanager
def _map_errors() -> Iterator[None]:
    """Turn httpcore errors into our typed errors (the message never includes response content)."""
    try:
        yield
    except httpcore.TimeoutException as e:
        raise SafeTimeoutError(f"timeout ({type(e).__name__})") from None
    except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.UnsupportedProtocol, httpcore.ProxyError) as e:
        raise SafeNetworkError(f"network error ({type(e).__name__})") from None


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, inner: Iterable[bytes]) -> None:
        self._inner = inner

    def __iter__(self) -> Iterator[bytes]:
        with _map_errors():
            yield from self._inner

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if close is not None:
            close()


class _PinnedTransport(httpx.BaseTransport):
    """An httpx transport over a plain httpcore pool that only connects to the vetted address."""

    def __init__(self, backend: _PinnedBackend) -> None:
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            http1=True,
            http2=False,
            retries=0,
            network_backend=backend,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_errors():
            resp = self._pool.handle_request(req)
        assert isinstance(resp.stream, Iterable)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_ResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    def close(self) -> None:
        self._pool.close()


# --- public API -------------------------------------------------------------------------------------------


def _build_headers(headers: t.Mapping[str, str] | None) -> httpx.Headers:
    """Validate the caller headers and add the forced ones (no header content in any error)."""
    try:
        items = list((headers or {}).items())
        for name, value in items:
            if _FORBIDDEN_CHARS.search(name) or _FORBIDDEN_CHARS.search(value):
                raise SafeHTTPError("invalid header")
        built = httpx.Headers(items)
    except UnicodeError, AttributeError, TypeError, ValueError:
        raise SafeHTTPError("invalid header") from None
    if any(name.lower() in _REFUSED_HEADERS for name in built):
        raise SafeHTTPError("header not allowed")
    built["Connection"] = "close"
    built["Accept-Encoding"] = "identity"
    return built


def safe_request(  # noqa: PLR0913
    method: str,
    url: str,
    *,
    headers: t.Mapping[str, str] | None = None,
    content: bytes | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allow_private: bool = False,
    allowed_hosts: Collection[str] | None = None,
    path_pattern: re.Pattern[str] | None = None,
    total_timeout: float | None = None,
) -> SafeResponse:
    """Send one request to an untrusted URL. See the module docstring for the guarantees.

    Args:
        method: The HTTP method.
        url: The target URL.
        headers: Extra request headers. ``Host`` and the hop-by-hop or framing headers (``Connection``,
            ``Keep-Alive``, ``Transfer-Encoding``, ``Content-Length``, ``TE``, ``Trailer``, ``Upgrade``,
            ``Proxy-Authorization``, ``Proxy-Connection``) are refused. ``Accept-Encoding`` is always
            overridden to ``identity``.
        content: The request body.
        max_bytes: The most raw body bytes to read. More bytes are dropped and ``truncated`` is set.
        allow_private: Allow ``http`` and private/loopback/CGNAT addresses (never link-local or metadata).
        allowed_hosts: If set, the host must be one of these (exact match).
        path_pattern: If set, the raw path must ``fullmatch`` it.
        total_timeout: A shorter total time budget in seconds. It can only lower ``TOTAL_TIMEOUT``, never raise it.
            The deadline also bounds every connect and read, so no other timeout needs a cap.

    Raises:
        BlockedTargetError: The target is refused by the policy.
        SafeHTTPError: A request header is invalid or not allowed.
        RedirectError: The response is a 3xx.
        SafeTimeoutError: A time limit ran out.
        SafeNetworkError: A connect, TLS or protocol error happened.
    """
    target = resolve_target(url, allow_private=allow_private, allowed_hosts=allowed_hosts, path_pattern=path_pattern)
    deadline = _monotonic() + (TOTAL_TIMEOUT if total_timeout is None else min(total_timeout, TOTAL_TIMEOUT))
    request_headers = _build_headers(headers)
    chunks: list[bytes] = []
    size = 0
    truncated = False
    try:
        with (
            httpx.Client(
                transport=_PinnedTransport(_PinnedBackend(target, deadline)),
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    connect=CONNECT_TIMEOUT, read=READ_TIMEOUT, write=READ_TIMEOUT, pool=CONNECT_TIMEOUT
                ),
            ) as client,
            client.stream(method, url, headers=request_headers, content=content) as response,
        ):
            if 300 <= response.status_code < 400:
                raise RedirectError(response.status_code)
            for chunk in response.iter_raw():
                if _monotonic() > deadline:
                    raise SafeTimeoutError("total deadline exceeded")
                if size + len(chunk) > max_bytes:
                    chunks.append(chunk[: max_bytes - size])
                    truncated = True
                    break
                chunks.append(chunk)
                size += len(chunk)
            status_code, response_headers = response.status_code, response.headers
    except httpx.TimeoutException as e:
        raise SafeTimeoutError(f"timeout ({type(e).__name__})") from None
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise SafeNetworkError(f"network error ({type(e).__name__})") from None
    return SafeResponse(
        status_code=status_code,
        headers=response_headers,
        body=b"".join(chunks),
        truncated=truncated,
        target=target,
    )
