"""Discord webhook provider."""

import json
import re
import typing as t
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from webhooks.providers.base import fixed_headers, parse_retry_after, truncate
from webhooks.types import Classified, InvalidCredentialsError, Outcome, OutgoingRequest, RenderedItem

ALLOWED_HOSTS = frozenset(
    {
        "discord.com",
        "discordapp.com",
        "ptb.discord.com",
        "canary.discord.com",
        "ptb.discordapp.com",
        "canary.discordapp.com",
    }
)
PATH_PATTERN = re.compile(r"/api(/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_-]+")  # ASCII digits: \d matches any
_THREAD_ID = re.compile(r"[0-9]+")
_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")

MAX_TITLE = 256
MAX_DESCRIPTION = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_EMBEDS = 10
MAX_TOTAL = 6000
_BLANK = "​"  # Discord refuses empty field names and values.

_MARKDOWN = re.compile(r"([\\*_~`|>#\-\[\]()<:])")

Embed = dict[str, t.Any]


def escape_markdown(text: str) -> str:
    """Backslash-escape the characters Discord treats as markdown, so user text cannot format or link.

    Discord drops the backslash before punctuation, so the escape is harmless where it is not needed.
    """
    return _MARKDOWN.sub(r"\\\1", text)


def _invalid(what: str) -> InvalidCredentialsError:
    return InvalidCredentialsError(f"Invalid Discord credentials: {what}")


def _embed_size(embed: Embed) -> int:
    size = len(embed["title"]) + len(embed.get("description", ""))
    return size + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])


def _fit_single(embed: Embed) -> Embed:
    """Shrink one embed so that it fits the total limit: the description first, then the fields."""
    over = _embed_size(embed) - MAX_TOTAL
    if over > 0 and embed.get("description"):
        embed["description"] = truncate(embed["description"], max(len(embed["description"]) - over, 0), escaped=True)
        if not embed["description"]:
            del embed["description"]
    while _embed_size(embed) > MAX_TOTAL and embed["fields"]:
        embed["fields"].pop()
    return embed


def _to_embed(item: RenderedItem) -> Embed:
    embed: Embed = {
        "title": truncate(item.title, MAX_TITLE, escaped=True) or _BLANK,
        "fields": [
            {
                "name": truncate(name, MAX_FIELD_NAME, escaped=True) or _BLANK,
                "value": truncate(value, MAX_FIELD_VALUE, escaped=True) or _BLANK,
                "inline": False,
            }
            for name, value in item.fields[:MAX_FIELDS]
        ],
    }
    if item.description:
        embed["description"] = truncate(item.description, MAX_DESCRIPTION, escaped=True)
    if item.url:
        embed["url"] = item.url
    return _fit_single(embed)


class DiscordProvider:
    """Send events as embeds to a Discord webhook URL."""

    key = "discord"
    max_items_per_claim = 10

    def validate_credentials(self, creds: dict[str, t.Any]) -> dict[str, t.Any]:
        """Validate the webhook URL and the optional thread id. Return the normalised credentials."""
        url = creds.get("url")
        host, path = self._check_url(url)
        thread_id = creds.get("thread_id")
        if thread_id is not None and not (isinstance(thread_id, str) and _THREAD_ID.fullmatch(thread_id)):
            raise _invalid("thread_id must be digits")
        return {"url": f"https://{host}{path}", "thread_id": thread_id or None}

    @staticmethod
    def _check_url(url: object) -> tuple[str, str]:
        """Return the lower-case host and the path of a valid webhook URL."""
        if not isinstance(url, str):
            raise _invalid("url is required")
        if _CONTROL.search(url):
            raise _invalid("url is malformed")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise _invalid("url is malformed") from None
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() != "https":
            raise _invalid("url must use https")
        if "@" in parts.netloc:
            raise _invalid("url must not contain user information")
        if port not in (None, 443):
            raise _invalid("url must use the default port")
        if "?" in url or "#" in url:
            raise _invalid("url must not contain a query or fragment")
        if host not in ALLOWED_HOSTS:
            raise _invalid("url host is not a Discord host")
        if not PATH_PATTERN.fullmatch(parts.path):
            raise _invalid("url path is not a Discord webhook path")
        return host, parts.path

    def target_hint(self, creds: dict[str, t.Any]) -> str:
        """Return the host and the last 4 characters of the webhook token."""
        parts = urlsplit(str(creds["url"]))
        token = parts.path.rsplit("/", 1)[-1]
        return f"{(parts.hostname or '').lower()} …{token[-4:]}"[:64]

    def build_requests(self, creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> list[OutgoingRequest]:
        """Pack embeds greedily: at most 10 embeds and 6000 characters per request."""
        url = f"{creds['url']}?wait=true"
        if creds.get("thread_id"):
            url += f"&thread_id={creds['thread_id']}"
        groups: list[tuple[list[Embed], list[UUID]]] = []
        total = 0
        for delivery_id, item in items:
            embed = _to_embed(item)
            size = _embed_size(embed)
            if not groups or len(groups[-1][0]) >= MAX_EMBEDS or total + size > MAX_TOTAL:
                groups.append(([], []))
                total = 0
            groups[-1][0].append(embed)
            groups[-1][1].append(delivery_id)
            total += size
        return [
            OutgoingRequest(
                url=url,
                body=json.dumps({"embeds": embeds, "allowed_mentions": {"parse": []}}).encode(),
                headers=fixed_headers("application/json"),
                delivery_ids=tuple(ids),
                allowed_hosts=ALLOWED_HOSTS,
                path_pattern=PATH_PATTERN,
            )
            for embeds, ids in groups
        ]

    def classify(self, status_code: int, headers: httpx.Headers, body: bytes) -> Classified:
        """Classify a Discord response."""
        if 200 <= status_code < 300:
            return Classified(Outcome.SUCCESS)
        if status_code == 429:
            return Classified(Outcome.RATE_LIMITED, self._retry_after(headers, body))
        if status_code in (401, 404):
            return Classified(Outcome.GONE)
        if 400 <= status_code < 500:
            return Classified(Outcome.PERMANENT)
        return Classified(Outcome.RETRY)

    @staticmethod
    def _retry_after(headers: httpx.Headers, body: bytes) -> float | None:
        try:
            value = json.loads(body).get("retry_after")
        except ValueError, AttributeError:
            value = None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < float("inf"):
            try:
                return float(value)
            except OverflowError:  # an int too big for a float
                pass
        return parse_retry_after(headers.get("Retry-After"))
