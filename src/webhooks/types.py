"""Types shared by the catalog, the providers and the delivery engine."""

import enum
import re
import typing as t
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from uuid import UUID


class EnvelopeOrganization(t.TypedDict):
    """The organization block of an envelope."""

    id: str
    slug: str
    name: str


class Envelope(t.TypedDict):
    """The payload envelope every provider renders. Additive changes only; a breaking change bumps schema_version."""

    id: str
    type: str
    schema_version: int
    created_at: str
    livemode: bool
    organization: EnvelopeOrganization | None
    data: dict[str, t.Any]


@dataclass(frozen=True)
class RenderedItem:
    """One event rendered for chat providers. Providers apply their own length limits."""

    title: str
    description: str
    url: str | None = None
    fields: tuple[tuple[str, str], ...] = ()
    standalone: bool = False  # Never coalesced with other items into one message (a summary keeps its body).
    envelope: Envelope | None = field(default=None, repr=False)  # Set for the generic provider only.


Renderer = Callable[[Envelope], RenderedItem]


@dataclass(frozen=True)
class OutgoingRequest:
    """One HTTP request a provider wants sent. Headers are the provider's fixed set, never caller-supplied."""

    url: str = field(repr=False)
    body: bytes = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    delivery_ids: tuple[UUID, ...]
    allowed_hosts: Collection[str] | None = None
    path_pattern: re.Pattern[str] | None = None


class Outcome(enum.StrEnum):
    """How the delivery engine treats a response or an error."""

    SUCCESS = "success"
    RETRY = "retry"  # network error, timeout, 5xx
    RATE_LIMITED = "rate_limited"  # 429: pause the destination, do not count a failure
    PERMANENT = "permanent"  # other 4xx, refused target, redirect
    GONE = "gone"  # the target no longer exists or the credentials are revoked: disable now


@dataclass(frozen=True)
class Classified:
    """A classified response. ``retry_after`` is in seconds, only for RATE_LIMITED."""

    outcome: Outcome
    retry_after: float | None = None


class InvalidCredentialsError(Exception):
    """Credentials or target do not pass validation. The message never contains the credential."""


Escape = Callable[[str], str]


def plain(text: str) -> str:
    """Leave the text as it is (Pushover is plain text)."""
    return text
