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


# Guards for the next attempt at #1781 (keeping code as typed): today plain nh3 removes all of these. Each case is an
# input that a code-span detector and a markdown renderer can read differently. The inline <strong>/<em> that the
# editor writes is kept.

X = "<img src=x onerror=alert(1)>"


@pytest.mark.parametrize(
    "text",
    [
        # Markup outside code next to or around a code span or fence.
        f"`ok` {X}",
        f"{X}`ok`",
        "`ok` <script>alert(1)</script>",
        "```\nok\n```\n<script>alert(1)</script>",
        f"<p>`{X}`</p>",
        f"<em>\n`{X}`\n</em>",
        f"<pre>\n```\n{X}\n```\n</pre>",
        # A backtick inside an attribute of a kept tag.
        '<a href="https://example.com" title="`" onmouseover="alert(1)`">x</a>',
        '<code class="`" onmouseover="alert(1)`">x</code>',
        # Backticks that CommonMark or marked pair differently from a naive detector.
        f"\\`{X}`",
        f"foo ` bar\n`{X}` baz",
        f"``{X}`",
        f"&#96;`{X}`",
        f"| a | b |\n|---|---|\n| `x | {X} | y` |",
        f"https://example.com/`{X}`",
        f"www.example.com/`{X}`",
        f"(https://example.com/a)`{X}`",
        f'[a](/u "`") `{X}`',
        f"[a](/u`) `{X}`",
        f"[a](<`>) `{X}`",
        f"[`] `{X}`\n\n[`]: /u",
        # Fences that a renderer pairs or ends differently.
        f"~~~\n```\n~~~\n{X}\n```",
        f"~~~ x y\ncode\n~~~\n{X}\n~~~",
        f"```\ncode\n```~~\n{X}\n```",
        f"  ```\n```\n{X}\n",
        f"> ```\n{X}\n```",
        f"- ```\n{X}\n```",
        f'[x]: /u "\n```\n"\n{X}\n```',
        # Autolinks with a scheme that is not allowed, or that take a backtick.
        "<javascript:alert(1)>",
        # An autolink the detector does not mask (a backtick in the address) pairs backticks differently.
        f"<`@x.co> `y` {X} `",
        "<1`@x.co> `y` <script>alert(1)</script> `",
        # Lowercasing changes the length of some characters: the URL check must not lose its place.
        f"İİİİhttps://`a ` b ` {X} `",
        # Characters that Python counts as whitespace and JavaScript does not.
        *[f"{start}a.b{char}`{X}`" for start in ("http://", "www.") for char in "\x1c\x1d\x1e\x1f\x85"],
        f"<https://a`> `{X}`",
    ],
)
def test_disallowed_html_around_code_is_removed(text: str) -> None:
    result = sanitize_markdown(text).lower()
    for live in ("onerror", "onmouseover", "<script", "javascript:"):
        assert live not in result


def test_strong_and_em_are_kept() -> None:
    text = "a <strong>bold</strong> and <em>soft</em> text"

    assert sanitize_markdown(text) == text


@pytest.mark.parametrize(
    "value,kept",
    [
        ("language-python", True),
        ("language-c-sharp", True),
        ("fixed inset-0", False),
        ("language-python extra", False),
        ("language-", False),
        ("x language-python", False),
    ],
)
def test_code_class_is_kept_only_for_a_language_class(value: str, kept: bool) -> None:
    out = sanitize_html(f'<pre><code class="{value}">x</code></pre>')
    assert (f'class="{value}"' in out) is kept
