"""Slack incoming webhook provider."""

import json
import re
import typing as t
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from webhooks.providers.base import ELLIPSIS, fixed_headers, parse_retry_after, truncate
from webhooks.types import Classified, InvalidCredentialsError, Outcome, OutgoingRequest, RenderedItem

HOST = "hooks.slack.com"
ALLOWED_HOSTS = frozenset({HOST})
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MRKDWN = re.compile(r"([*_~`])")
_LEADING_QUOTE = re.compile(r"^>", re.MULTILINE)
_ZWSP = "​"  # U+200B
PATH_PATTERN = re.compile(r"/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+")
_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")
_PARTIAL_ENTITY = re.compile(r"&[a-z]*$")

MAX_HEADER = 150
MAX_SECTION = 3000
MAX_TEXT = 3000
MAX_BLOCKS = 50


def _invalid(what: str) -> InvalidCredentialsError:
    return InvalidCredentialsError(f"Invalid Slack credentials: {what}")


def _escape(text: str) -> str:
    """Escape the three characters Slack treats as control characters. This also defuses <!channel> and <@U123>."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_mrkdwn(text: str) -> str:
    """Stop user text from opening Slack formatting: put a zero-width space after each of ``* _ ~`` and a backtick.

    Slack mrkdwn has no escape syntax. The provider already escapes ``& < >``, which stops links and mentions.
    The zero-width space also keeps the ``**bold**`` conversion from matching inside a name.
    A zero-width space before a ``>`` at the start of a line stops a block quote.
    """
    return _LEADING_QUOTE.sub(_ZWSP + ">", _MRKDWN.sub("\\1" + _ZWSP, text))


def _description(text: str) -> str:
    """Escape, then turn Discord ``**bold**`` (from shared renderers) into Slack ``*bold*``."""
    return _BOLD.sub(r"*\1*", _escape(text))


def _cut(text: str, limit: int) -> str:
    """Cut escaped ``text`` to ``limit`` characters without splitting an ``&amp;``-style entity."""
    if len(text) <= limit:
        return text
    return _PARTIAL_ENTITY.sub("", text[: limit - 1]).rstrip() + ELLIPSIS


def _section(text: str) -> dict[str, t.Any]:
    # verbatim stops Slack turning a bare @here/@channel in user text into a broadcast mention.
    return {"type": "section", "text": {"type": "mrkdwn", "text": _cut(text, MAX_SECTION), "verbatim": True}}


def _body(item: RenderedItem) -> dict[str, t.Any]:
    title = _escape(item.title)
    blocks: list[dict[str, t.Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": truncate(item.title, MAX_HEADER) or " "}}
    ]
    plain = [title]
    if item.description:
        description = _description(item.description)
        blocks.append(_section(description))
        plain.append(description)
    if item.fields:
        lines = [f"*{_escape(name)}*: {_escape(value)}" for name, value in item.fields]
        blocks.append(_section("\n".join(lines)))
        plain += lines
    if item.url and item.url.startswith("https://"):
        blocks.append(_section(f"<{item.url.replace('|', '%7C').replace('>', '%3E').replace('<', '%3C')}|Open>"))
    return {"text": _cut("\n".join(plain), MAX_TEXT), "blocks": blocks[:MAX_BLOCKS]}


class SlackProvider:
    """Send each event as a message to a Slack incoming webhook URL."""

    key = "slack"
    max_items_per_claim = 1  # One message per event: Slack has no cheap way to coalesce blocks.

    def validate_credentials(self, creds: dict[str, t.Any]) -> dict[str, t.Any]:
        """Validate the webhook URL. Return the normalised credentials."""
        url = creds.get("url")
        if not isinstance(url, str):
            raise _invalid("url is required")
        if _CONTROL.search(url):
            raise _invalid("url is malformed")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise _invalid("url is malformed") from None
        if parts.scheme.lower() != "https":
            raise _invalid("url must use https")
        if "@" in parts.netloc:
            raise _invalid("url must not contain user information")
        if port not in (None, 443):
            raise _invalid("url must use the default port")
        if "?" in url or "#" in url:
            raise _invalid("url must not contain a query or fragment")
        if (parts.hostname or "").lower() != HOST:
            raise _invalid("url host is not hooks.slack.com")
        if not PATH_PATTERN.fullmatch(parts.path):
            raise _invalid("url path is not a Slack webhook path")
        return {"url": f"https://{HOST}{parts.path}"}

    def target_hint(self, creds: dict[str, t.Any]) -> str:
        """Return the host and the last 4 characters of the webhook token."""
        token = urlsplit(str(creds["url"])).path.rsplit("/", 1)[-1]
        return f"{HOST} …{token[-4:]}"

    def build_requests(self, creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> list[OutgoingRequest]:
        """Build one request per item."""
        return [
            OutgoingRequest(
                url=creds["url"],
                body=json.dumps(_body(item)).encode(),
                headers=fixed_headers("application/json"),
                delivery_ids=(delivery_id,),
                allowed_hosts=ALLOWED_HOSTS,
                path_pattern=PATH_PATTERN,
            )
            for delivery_id, item in items
        ]

    def classify(self, status_code: int, headers: httpx.Headers, body: bytes) -> Classified:
        """Classify a Slack response."""
        if 200 <= status_code < 300:
            return Classified(Outcome.SUCCESS)
        if status_code == 429:
            return Classified(Outcome.RATE_LIMITED, parse_retry_after(headers.get("Retry-After")))
        if status_code in (403, 404, 410):
            return Classified(Outcome.GONE)
        if 400 <= status_code < 500:
            return Classified(Outcome.PERMANENT)
        return Classified(Outcome.RETRY)
