"""Regression tests for #1739: HTML entities must not leak into Telegram and in-app markdown bodies."""

import pytest

from notifications.utils import decode_entities, sanitize_for_telegram


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("join&nbsp;us", "join us"),
        ("it&#39;s", "it's"),
        ("a&#x27;b", "a'b"),
        ("x?a=1&amp;b=2", "x?a=1&b=2"),
        ("&lt;b&gt;", "&lt;b&gt;"),
        ("&#60;b&#62;", "&lt;b&gt;"),
        ("AT&T &unknownthing; rocks", "AT&T &unknownthing; rocks"),
    ],
)
def test_decode_entities(raw: str, expected: str) -> None:
    """Entities become characters, but ``<`` and ``>`` stay escaped."""
    assert decode_entities(raw) == expected


def test_decode_entities_keep_amp() -> None:
    """Telegram mode keeps ``&`` escaped."""
    assert decode_entities("a&amp;b&#38;c&nbsp;d", keep_amp=True) == "a&amp;b&amp;c d"


@pytest.mark.parametrize(
    ("html_in", "expected"),
    [
        ("<p>join&nbsp;using this link</p>", "join using this link"),
        ("<p>it&#39;s</p>", "it's"),
        ('<a href="https://x.io/?a=1&amp;b=2">go</a>', '<a href="https://x.io/?a=1&amp;b=2">go</a>'),
        ("<p>1 &lt; 2 &amp; 3</p>", "1 &lt; 2 &amp; 3"),
    ],
)
def test_sanitize_for_telegram_decodes_entities(html_in: str, expected: str) -> None:
    """Telegram only knows lt, gt, amp and quot; everything else is decoded."""
    assert sanitize_for_telegram(html_in) == expected
