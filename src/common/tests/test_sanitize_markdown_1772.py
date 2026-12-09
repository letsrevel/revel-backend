"""Regression tests for #1772: ``sanitize_markdown`` must not store ``&``, ``<`` and ``>`` as HTML entities."""

import random

import pytest

from common.sanitizers import sanitize_html, sanitize_markdown


@pytest.mark.parametrize(
    "text",
    [
        "Tom & Jerry",
        "> quote\n\n1 < 2",
        "[l](http://a?x=1&y=2)",
        "AT&T",
        "x <3 y",
        "| a | b |\n|---|---|\n| Q&A | 1 < 2 |",
        "?a=1&yen=5&copy=2",
        # Typed entities are the author's text: they stay byte-identical.
        "&lt;script&gt;",
        "&#60;script&#62;",
        "&amp;lt;",
    ],
)
def test_text_is_stored_as_typed(text: str) -> None:
    assert sanitize_markdown(text) == text


def test_crlf_is_normalised_to_lf() -> None:
    assert sanitize_markdown("Tom & Jerry\r\nx") == "Tom & Jerry\nx"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<br/> & x", "<br> & x"),
        ("<b>unclosed & x", "<b>unclosed & x</b>"),
    ],
)
def test_fallback_keeps_nh3_output_with_inert_escapes_decoded(text: str, expected: str) -> None:
    assert sanitize_markdown(text) == expected


XSS = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    '<a href="javascript:alert(1)">x</a>',
    '<a href="javascript%3Aalert(1)">x</a>',
    "<<script>script>alert(1)<</script>/script>",
    "<svg onload=alert(1)>",
    "<!-- c --><b>x</b>",
    "&lt;img src=x onerror=alert(1)&gt; & x",
    # Known harmless: the HTML5 parser reads the "&#x72;el" attribute name literally, so nh3 drops it.
    '<a href="http://x" &#x72;el="noopener noreferrer">l</a>',
]


@pytest.mark.parametrize("text", XSS)
def test_xss_is_neutralised(text: str) -> None:
    out = sanitize_markdown(text)
    lowered = out.lower()
    if "&lt;img src=x onerror" not in text:  # typed entities are plain text, not markup
        assert "onerror" not in lowered
    assert "<script" not in lowered
    assert "javascript:" not in lowered
    # The browser sees the same DOM as with the old sanitizer.
    assert sanitize_html(out) == sanitize_html(sanitize_html(text))


_ATOMS = ["&", "<", ">", "&amp;", "&lt;", "<b>", "</b>", "<script>", '<a href="http://x?a=1&b=2">', "</a>", "\r\n"]
_ATOMS += ["&copy", "text", "`"]


def _fuzz_inputs() -> list[str]:
    rng = random.Random(1772)
    return ["".join(rng.choices(_ATOMS, k=rng.randint(1, 8))) for _ in range(2000)]


def test_fuzz_same_dom_as_before_and_idempotent() -> None:
    for value in _fuzz_inputs():
        out = sanitize_markdown(value)
        normalised = value.replace("\r\n", "\n")
        assert sanitize_html(out) == sanitize_html(sanitize_html(normalised)), repr(value)
        once = sanitize_html(normalised)
        if sanitize_html(once) != once:  # nh3 itself is not idempotent here
            continue
        assert sanitize_markdown(out) == out, repr(value)


def test_fuzz_text_without_tags_is_stored_as_typed() -> None:
    atoms = ["&", ">", " ", "text", "&amp;", "&lt;", "&copy", "`", "\r\n", "a=1&b=2"]
    rng = random.Random(1772)
    for _ in range(500):
        value = "".join(rng.choices(atoms, k=rng.randint(1, 8)))
        assert sanitize_markdown(value) == value.replace("\r\n", "\n"), repr(value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("&gt; not quote <br/>", "&gt; not quote <br>"),
        ("`&lt;3` <br/>", "`&lt;3` <br>"),
        ("&amp; <br/>", "&amp; <br>"),
        ("x <b onclick=1>y</b> &gt; z", "x <b>y</b> &gt; z"),
    ],
)
def test_fallback_keeps_typed_entities(text: str, expected: str) -> None:
    out = sanitize_markdown(text)
    assert out == expected
    assert sanitize_markdown(out) == out


def test_sentinel_characters_in_the_input_are_still_sanitized() -> None:
    text = "\ue000<img src=x onerror=alert(1)>\ue001<script>alert(1)</script> &amp; \ue002 &lt;"
    out = sanitize_markdown(text)
    assert "onerror" not in out
    assert "<script" not in out.lower()
    assert sanitize_markdown(out) == out
