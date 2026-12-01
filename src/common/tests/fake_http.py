"""A recording fake ``httpcore`` network backend, so HTTP tests never touch the network."""

import ssl
import typing as t
from collections.abc import Callable, Iterable

import httpcore


def http_response(
    status: int = 200,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    *,
    content_length: bool = True,
) -> bytes:
    """Build raw HTTP/1.1 response bytes."""
    head = {"Content-Type": "application/octet-stream", **(headers or {})}
    if content_length:
        head["Content-Length"] = str(len(body))
    lines = [f"HTTP/1.1 {status} Test"] + [f"{k}: {v}" for k, v in head.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class FakeStream(httpcore.NetworkStream):
    """Serves canned chunks and records what is written and the TLS server name."""

    def __init__(self, chunks: list[bytes], on_read: Callable[[], None] | None) -> None:
        self._chunks = list(chunks)
        self._on_read = on_read
        self.written: list[bytes] = []
        self.server_hostname: str | None = None
        self.tls_contexts: list[ssl.SSLContext] = []
        self.read_timeouts: list[float | None] = []
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self.read_timeouts.append(timeout)
        if self._on_read is not None:
            self._on_read()
        return self._chunks.pop(0) if self._chunks else b""

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written.append(buffer)

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.NetworkStream:
        self.server_hostname = server_hostname
        self.tls_contexts.append(ssl_context)
        return self

    def get_extra_info(self, info: str) -> t.Any:
        return None


class FakeBackend(httpcore.NetworkBackend):
    """Records dialed ``(host, port)`` and serves the same canned chunks on every connection.

    Hosts in ``fail_hosts`` refuse to connect.
    """

    def __init__(
        self,
        chunks: Iterable[bytes],
        *,
        on_read: Callable[[], None] | None = None,
        on_connect: Callable[[], None] | None = None,
        connect_error: Exception | None = None,
        fail_hosts: set[str] | None = None,
    ) -> None:
        self.chunks = list(chunks)
        self.on_read = on_read
        self.on_connect = on_connect
        self.connect_error = connect_error
        self.fail_hosts = fail_hosts or set()
        self.dialed: list[tuple[str, int]] = []
        self.connect_timeouts: list[float | None] = []
        self.streams: list[FakeStream] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        self.dialed.append((host, port))
        self.connect_timeouts.append(timeout)
        if self.on_connect is not None:
            self.on_connect()
        if self.connect_error is not None:
            raise self.connect_error
        if host in self.fail_hosts:
            raise httpcore.ConnectError("refused")
        stream = FakeStream(self.chunks, self.on_read)
        self.streams.append(stream)
        return stream

    @property
    def raw_requests(self) -> list[bytes]:
        """The bytes written on each connection."""
        return [b"".join(s.written) for s in self.streams]

    @property
    def request_lines(self) -> list[str]:
        """The request line (``GET /path HTTP/1.1``) of each request."""
        return [raw.split(b"\r\n", 1)[0].decode() for raw in self.raw_requests]

    @property
    def hosts(self) -> list[str]:
        """The ``Host`` header of each request."""
        found: list[str] = []
        for raw in self.raw_requests:
            for line in raw.split(b"\r\n"):
                if line.lower().startswith(b"host:"):
                    found.append(line.split(b":", 1)[1].strip().decode())
        return found
