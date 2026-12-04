"""Tests for the Discord provider."""

import json
import typing as t
import uuid

import httpx
import pytest

from webhooks.providers.discord import ALLOWED_HOSTS, PATH_PATTERN, DiscordProvider
from webhooks.providers.registry import get_provider
from webhooks.types import InvalidCredentialsError, Outcome, RenderedItem

URL = "https://discord.com/api/webhooks/123456789/abcDEF_-ghijklmnop"
provider = DiscordProvider()


def _items(n: int, **kwargs: t.Any) -> list[tuple[uuid.UUID, RenderedItem]]:
    return [(uuid.uuid4(), RenderedItem(title=f"t{i}", description="d", **kwargs)) for i in range(n)]


def _embeds(req_body: bytes) -> list[dict[str, t.Any]]:
    return t.cast(list[dict[str, t.Any]], json.loads(req_body)["embeds"])


def _size(embed: dict[str, t.Any]) -> int:
    return (
        len(embed["title"])
        + len(embed.get("description", ""))
        + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])
    )


@pytest.mark.parametrize(
    "url",
    [
        URL,
        "https://DISCORD.com/api/webhooks/1/abc",
        "https://ptb.discordapp.com/api/v10/webhooks/1/a_b-c",
        "https://canary.discord.com:443/api/webhooks/1/abc",
    ],
)
def test_validate_accepts(url: str) -> None:
    out = provider.validate_credentials({"url": url})
    assert out["thread_id"] is None
    assert out["url"].startswith("https://") and out["url"].split("/")[2] == out["url"].split("/")[2].lower()


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com/api/webhooks/1/abc",
        "https://discord.com.evil.net/api/webhooks/1/abc",
        "https://evildiscord.com/api/webhooks/1/abc",
        "http://discord.com/api/webhooks/1/abc",
        "https://user:pw@discord.com/api/webhooks/1/abc",
        "https://user@discord.com/api/webhooks/1/abc",
        "https://discord.com:8443/api/webhooks/1/abc",
        "https://discord.com/api/webhooks/1/abc?x=1",
        "https://discord.com/api/webhooks/1/abc?",
        "https://discord.com/api/webhooks/1/abc#f",
        "https://discord.com/api/webhooks/x/abc",
        "https://discord.com/api/webhooks/1/abc/extra",
        "https://discord.com/other/webhooks/1/abc",
        "https://discord.com/api/webhooks/1/abc\n",
        "https://discord.com:abc/api/webhooks/1/abc",
        "https://discord.com/api/webhooks/\u0661/abc",  # a non-ASCII digit: safe_http would refuse the path
        "https://discord.com/api/v\u0661/webhooks/1/abc",
        "",
    ],
)
def test_validate_rejects(url: str) -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        provider.validate_credentials({"url": url})
    assert "abc" not in str(exc.value)


def test_validate_rejects_non_string_url() -> None:
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials({"url": 5})
    with pytest.raises(InvalidCredentialsError):
        provider.validate_credentials({})


def test_thread_id() -> None:
    assert provider.validate_credentials({"url": URL, "thread_id": "99"})["thread_id"] == "99"
    assert provider.validate_credentials({"url": URL, "thread_id": None})["thread_id"] is None
    for bad in ("9a", "", " 1", 5, "\u0661"):
        with pytest.raises(InvalidCredentialsError):
            provider.validate_credentials({"url": URL, "thread_id": bad})


def test_target_hint_and_registry() -> None:
    assert provider.target_hint({"url": URL}) == "discord.com …mnop"
    assert get_provider("discord") is not None
    with pytest.raises(ValueError):
        get_provider("nope")


def test_request_shape() -> None:
    items = _items(1, url="https://x.test/e")
    creds = provider.validate_credentials({"url": URL, "thread_id": "77"})
    (req,) = provider.build_requests(creds, items)
    assert req.url == f"{URL}?wait=true&thread_id=77"
    assert req.allowed_hosts == ALLOWED_HOSTS and req.path_pattern is PATH_PATTERN
    assert dict(req.headers) == {"Content-Type": "application/json", "User-Agent": "Revel-Webhooks/1"}
    assert json.loads(req.body)["allowed_mentions"] == {"parse": []}
    assert _embeds(req.body)[0]["url"] == "https://x.test/e"
    assert provider.build_requests(creds, []) == []
    (no_thread,) = provider.build_requests({"url": URL}, items)
    assert no_thread.url == f"{URL}?wait=true"


def test_embed_limits() -> None:
    fields = tuple((f"n{i}" * 200, "v" * 2000) for i in range(30))
    item = RenderedItem(title="T" * 500, description="D" * 9000, fields=fields)
    (req,) = provider.build_requests({"url": URL}, [(uuid.uuid4(), item)])
    (embed,) = _embeds(req.body)
    assert len(embed["title"]) == 256 and embed["title"].endswith("…")
    assert len(embed.get("description", "")) <= 4096
    assert len(embed["fields"]) <= 25
    assert all(len(f["name"]) <= 256 and len(f["value"]) <= 1024 and f["inline"] is False for f in embed["fields"])
    assert _size(embed) <= 6000


def test_empty_field_values_are_made_non_empty() -> None:
    item = RenderedItem(title="", description="", fields=(("", ""),))
    (req,) = provider.build_requests({"url": URL}, [(uuid.uuid4(), item)])
    (embed,) = _embeds(req.body)
    assert embed["title"] and "description" not in embed
    assert embed["fields"][0]["name"] and embed["fields"][0]["value"]


def test_splits_at_ten_embeds() -> None:
    items = _items(23)
    reqs = provider.build_requests({"url": URL}, items)
    assert [len(r.delivery_ids) for r in reqs] == [10, 10, 3]
    assert [i for r in reqs for i in r.delivery_ids] == [d for d, _ in items]


def test_splits_at_6000_chars() -> None:
    items = [(uuid.uuid4(), RenderedItem(title="t", description="x" * 2500)) for _ in range(3)]
    reqs = provider.build_requests({"url": URL}, items)
    assert [len(r.delivery_ids) for r in reqs] == [2, 1]
    for r in reqs:
        assert sum(_size(e) for e in _embeds(r.body)) <= 6000


def test_single_oversize_embed_is_shrunk() -> None:
    fields = tuple((f"n{i}", "v" * 1000) for i in range(25))
    item = RenderedItem(title="t", description="D" * 4000, fields=fields)
    (req,) = provider.build_requests({"url": URL}, [(uuid.uuid4(), item)])
    (embed,) = _embeds(req.body)
    assert _size(embed) <= 6000
    assert "description" not in embed  # The description goes first ...
    assert len(embed["fields"]) == 5  # ... then fields are popped from the end until it fits.
    assert [f["name"] for f in embed["fields"]] == ["n0", "n1", "n2", "n3", "n4"]


def test_oversize_embed_trims_the_description_before_any_field() -> None:
    fields = tuple((f"n{i}", "v" * 1000) for i in range(2))
    item = RenderedItem(title="t", description="D" * 4000, fields=fields)
    (req,) = provider.build_requests({"url": URL}, [(uuid.uuid4(), item)])
    (embed,) = _embeds(req.body)
    assert _size(embed) <= 6000
    assert len(embed["fields"]) == 2
    assert 3900 < len(embed["description"]) < 4000


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(200, Outcome.SUCCESS), (204, Outcome.SUCCESS), (401, Outcome.GONE), (404, Outcome.GONE), (400, Outcome.PERMANENT)]
    + [(403, Outcome.PERMANENT), (500, Outcome.RETRY), (503, Outcome.RETRY), (302, Outcome.RETRY)],
)
def test_classify(status: int, outcome: Outcome) -> None:
    assert provider.classify(status, httpx.Headers(), b"").outcome == outcome


def test_classify_429() -> None:
    got = provider.classify(429, httpx.Headers({"Retry-After": "9"}), b'{"retry_after": 1.5}')
    assert (got.outcome, got.retry_after) == (Outcome.RATE_LIMITED, 1.5)
    got = provider.classify(429, httpx.Headers({"Retry-After": "9"}), b"not json")
    assert got.retry_after == 9.0
    assert provider.classify(429, httpx.Headers(), b"[1]").retry_after is None
    assert provider.classify(429, httpx.Headers({"Retry-After": "x"}), b'{"retry_after": "a"}').retry_after is None
    assert provider.classify(429, httpx.Headers(), b"\xff\xfe").outcome == Outcome.RATE_LIMITED
    huge = b'{"retry_after": 1' + b"0" * 400 + b"}"  # too big for a float: fall back to the header
    assert provider.classify(429, httpx.Headers({"Retry-After": "9"}), huge).retry_after == 9.0


def test_escape_markdown() -> None:
    from webhooks.providers.discord import escape_markdown

    assert escape_markdown("[a](b) **x** _y_ ~z~ `c` > # - <@1> :e: \\") == (
        "\\[a\\]\\(b\\) \\*\\*x\\*\\* \\_y\\_ \\~z\\~ \\`c\\` \\> \\# \\- \\<@1\\> \\:e\\: \\\\"
    )
    assert escape_markdown("plain 123") == "plain 123"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ab\\\\cdef", "ab\\\\…"),  # an even run of backslashes stays
        ("abc\\*def", "abc…"),  # an odd trailing backslash is dropped
        ("a\\\\\\*def", "a\\\\…"),  # three backslashes: one is dropped
        ("ab \\xyz", "ab…"),  # no space is left before the ellipsis
    ],
)
def test_truncate_never_ends_with_a_lone_backslash(text: str, expected: str) -> None:
    from webhooks.providers.base import truncate

    assert truncate(text, 5, escaped=True) == expected


def test_truncate_keeps_a_literal_backslash_in_plain_text() -> None:
    from webhooks.providers.base import truncate

    assert truncate("abc\\*def", 5) == "abc\\…"


def test_long_escaped_title_never_ends_with_a_lone_backslash() -> None:
    from webhooks.providers.discord import MAX_TITLE

    title = "a" * (MAX_TITLE - 2) + "\\*tail"
    (req,) = DiscordProvider().build_requests(
        {"url": URL}, [(uuid.uuid4(), RenderedItem(title=title, description="d"))]
    )
    assert json.loads(req.body)["embeds"][0]["title"] == "a" * (MAX_TITLE - 2) + "…"
