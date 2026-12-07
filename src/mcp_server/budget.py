"""Output budget of an MCP tool result: long texts are cut to fit, and the result says so."""

import json
import typing as t

MAX_CHARS = 40_000
"""Characters of JSON a tool result may hold (the text content; ``structuredContent`` is the same object)."""

CAPS = (8000, 4000, 2000, 1000, 500, 250, 120)
"""Longest text kept per string field, tried in turn until the result fits."""

KEEP = frozenset({"id", "slug", "url", "next", "previous", "count", "page"})
"""Fields never cut: identifiers and pagination."""

OVER = (
    "The result is over 40,000 characters even with long texts cut: the page has too many items. "
    "Ask for a smaller page_size, or the next page."
)
"""The hint when cutting texts was not enough (many short items)."""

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


def fit(out: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return ``out`` when it fits ``MAX_CHARS``, else a copy with long strings cut and ``output_truncated`` set.

    When cutting every string to the smallest cap still does not fit, the result carries the ``OVER`` hint.
    """
    if _size(out) <= MAX_CHARS:
        return out
    cut = out
    for cap in CAPS:
        cut = {**_cut(out, cap), "output_truncated": True, "truncation_hint": HINT}
        if _size(cut) <= MAX_CHARS:
            return cut
    return {**cut, "truncation_hint": OVER}
