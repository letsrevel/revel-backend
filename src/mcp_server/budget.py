"""Output budget of an MCP tool result: long texts are cut to fit, and the result says so."""

import json
import typing as t

MAX_CHARS = 40_000
"""Characters of JSON a tool result may hold (the text content; ``structuredContent`` is the same object)."""

CAPS = (8000, 4000, 2000, 1000, 500, 250, 120)
"""Longest text kept per string field, tried in turn until the result fits."""

KEEP = frozenset({"id", "slug", "url", "next", "previous", "count", "page"})
"""Fields never cut: identifiers and pagination."""

TOP_KEEP = KEEP | {"version"}
"""Top-level fields the last fallback keeps: also the ``version`` for ``If-Match`` (#1777). Only at the top level,
so a ``version`` key inside free-form data (venue metadata) is still cut."""

OVER = (
    "The result is over 40,000 characters even with long texts cut, so lists were shortened and some items are "
    "missing. Use filters, a smaller page_size where the tool has one, or a tool that returns one item."
)
"""The hint when cutting texts was not enough (many short items): lists were shortened."""

LIST_LIMITS = (200, 100, 50, 20, 10, 5, 1)
"""Most items kept in every list, tried in turn after the smallest string cap."""

HINT = (
    "The result was cut to about 40,000 characters: long texts are shortened. "
    "Ask for a smaller page_size, or the next page, to get the rest."
)


def _size(value: t.Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _cut(value: t.Any, cap: int, key: str | None = None) -> t.Any:
    if isinstance(value, str):
        return value if key in KEEP or len(value) <= cap else value[:cap] + "…"
    if isinstance(value, list):
        return [_cut(item, cap, key) for item in value]
    if isinstance(value, dict):
        return {k: _cut(v, cap, k) for k, v in value.items()}
    return value


def _shorten(value: t.Any, limit: int) -> t.Any:
    if isinstance(value, list):
        return [_shorten(item, limit) for item in value[:limit]]
    if isinstance(value, dict):
        return {k: _shorten(v, limit) for k, v in value.items()}
    return value


def fit(out: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return ``out`` when it fits ``MAX_CHARS``, else a smaller copy with ``output_truncated`` set.

    Long strings are cut first. When the smallest cap is not enough, every list (at any depth) is shortened, and the
    result carries the ``OVER`` hint. When even one item per list does not fit, only the scalar ``KEEP`` fields stay.
    """
    if _size(out) <= MAX_CHARS:
        return out
    for cap in CAPS:
        cut = {**_cut(out, cap), "output_truncated": True, "truncation_hint": HINT}
        if _size(cut) <= MAX_CHARS:
            return cut
    for limit in LIST_LIMITS:
        short = {**_shorten(cut, limit), "output_truncated": True, "truncation_hint": OVER}
        if _size(short) <= MAX_CHARS:
            return short
    kept = {k: v for k, v in out.items() if k in TOP_KEEP and not isinstance(v, (dict, list))}
    return {**kept, "output_truncated": True, "truncation_hint": OVER}
