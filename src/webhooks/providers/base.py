"""The provider contract and shared helpers."""

import typing as t
from uuid import UUID

import httpx

from webhooks.types import Classified, OutgoingRequest, RenderedItem

USER_AGENT = "Revel-Webhooks/1"
ELLIPSIS = "…"


def truncate(text: str, limit: int, *, escaped: bool = False) -> str:
    """Cut ``text`` to ``limit`` characters. A cut ends with an ellipsis that counts in the limit.

    Set ``escaped`` for backslash-escaped Markdown: the cut then never ends with a lone backslash.
    """
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    cut = text[: limit - 1].rstrip()
    if escaped and (len(cut) - len(cut.rstrip("\\"))) % 2:
        cut = cut[:-1].rstrip()  # An odd trailing backslash would escape the ellipsis or the markup after it.
    return cut + ELLIPSIS


def fixed_headers(content_type: str) -> dict[str, str]:
    """Return the only headers a provider ever sends."""
    return {"Content-Type": content_type, "User-Agent": USER_AGENT}


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header given in seconds. Return None when it is absent or not a number."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 and seconds == seconds and seconds != float("inf") else None


class Provider(t.Protocol):
    """A chat or push provider. Instances are stateless."""

    key: str
    max_items_per_claim: int

    def validate_credentials(self, creds: dict[str, t.Any]) -> dict[str, t.Any]:
        """Check the credential shape offline and return the normalised credentials.

        Raises:
            InvalidCredentialsError: The shape is wrong. The message never contains a credential value.
        """
        ...

    def target_hint(self, creds: dict[str, t.Any]) -> str:
        """Return a short label (at most 64 characters) that shows no secret beyond its last 4 characters."""
        ...

    def build_requests(self, creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> list[OutgoingRequest]:
        """Coalesce items into requests. Each delivery id lands in exactly one request."""
        ...

    def classify(self, status_code: int, headers: httpx.Headers, body: bytes) -> Classified:
        """Map a response to an outcome. Never raises on a malformed body."""
        ...
