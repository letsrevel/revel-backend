"""HTML/markdown sanitization helpers for Revel.

These functions provide the sanitization layer used by ``MarkdownField`` (see
``common/fields.py``) and by backend-rendered content (emails, Telegram). They are
kept separate from the field classes so the security-sensitive allowlists live in
one focused module.
"""

from __future__ import annotations

import html
import re
from urllib.parse import unquote, urlparse

import nh3
import structlog

# Allowed HTML tags for markdown content - intentionally restrictive
ALLOWED_TAGS = {
    # Text formatting
    "p",
    "br",
    "hr",
    "strong",
    "em",
    "b",
    "i",
    "u",
    "s",
    "code",
    "pre",
    # Headers
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    # Lists
    "ul",
    "ol",
    "li",
    # Links and quotes
    "a",
    "blockquote",
    # Tables
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
}

# Allowed URL schemes - no javascript, data, etc.
ALLOWED_URL_SCHEMES = {"http", "https", "mailto"}

# Allowed attributes per tag
# Note: "rel" on <a> is handled automatically by nh3's link_rel parameter
ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title"},
    "abbr": {"title"},
    "acronym": {"title"},
    "code": {"class"},  # For syntax highlighting
    "th": {"align", "valign", "scope"},
    "td": {"align", "valign"},
}


_CODE_CLASS_RE = re.compile(r"language-[\w-]+")


def _filter_attributes(
    element: str,
    attribute: str,
    value: str,
) -> str | None:
    """Filter attributes for HTML elements.

    This callback supplements nh3's url_schemes validation by also checking
    URL-decoded values. While nh3 validates schemes directly, it doesn't
    decode URLs first, so encoded attacks like "javascript%3Aalert(1)"
    would bypass the url_schemes check. This filter catches those.

    Args:
        element: The HTML element name
        attribute: The attribute name
        value: The attribute value

    Returns:
        The value if allowed, None to remove
    """
    if element == "a" and attribute == "href":
        # Decode URL to catch encoded attacks like javascript%3A -> javascript:
        decoded_value = unquote(value)
        parsed = urlparse(decoded_value)
        if parsed.scheme and parsed.scheme not in ALLOWED_URL_SCHEMES:
            return None

    if element == "code" and attribute == "class" and not _CODE_CLASS_RE.fullmatch(value):
        # Only the ``language-xyz`` class that markdown fences emit; any other class could
        # pick up the page's own CSS or script hooks.
        return None

    return value


def sanitize_html(html: str | None) -> str:
    """Sanitize HTML using nh3 with a safe allowlist.

    This function removes potentially dangerous HTML elements and attributes
    while preserving safe formatting. Images, iframes, SVGs, and other
    potentially dangerous elements are not allowed.

    Args:
        html: The HTML string to sanitize (can be None)

    Returns:
        Sanitized HTML string safe for rendering, or empty string if None
    """
    if not html:
        return ""

    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=_filter_attributes,
        url_schemes=ALLOWED_URL_SCHEMES,
        strip_comments=True,
    )


# An escape that is plain text in HTML5 when decoded: "&amp;" not followed by a character that could start a
# character reference (named, legacy no-semicolon, numeric), "&lt;" not followed by a character that could start
# a tag, comment or processing instruction, and any "&gt;".
_INERT_ESCAPE_RE = re.compile(r"&amp;(?![A-Za-z0-9#])|&lt;(?![A-Za-z/!?])|&gt;")
_INERT_ESCAPES = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}


def _decode_inert_escapes(html_text: str) -> str:
    """Decode the escapes in nh3 output that parse to the same DOM when written as plain characters."""
    return _INERT_ESCAPE_RE.sub(lambda match: _INERT_ESCAPES[match.group()], html_text)


# Private-use stand-ins for the entities a user typed, so the fallback decode only touches escapes nh3 added.
# Only &amp; &lt; &gt;: a stand-in for any other reference (e.g. "&#115;" in an href) would hide a scheme letter
# from nh3's URL check and restore it afterwards. Other typed references may be decoded in this branch.
_TYPED_ENTITY_RE = re.compile(r"&(?:amp|lt|gt);")
_TYPED_TO_SENTINEL = {"&amp;": "", "&lt;": "", "&gt;": ""}
_SENTINEL_TO_TYPED = {sentinel: entity for entity, sentinel in _TYPED_TO_SENTINEL.items()}
_SENTINEL_RE = re.compile("[-]")


def _sanitize_keeping_typed_entities(text: str) -> str:
    """nh3 output with its own inert escapes decoded and the entities the user typed kept as typed."""
    if _SENTINEL_RE.search(text):  # ponytail: the input already uses the stand-ins, so typed entities may decode
        return _decode_inert_escapes(sanitize_html(text))
    protected = _TYPED_ENTITY_RE.sub(lambda match: _TYPED_TO_SENTINEL[match.group()], text)
    cleaned = _decode_inert_escapes(sanitize_html(protected))
    return _SENTINEL_RE.sub(lambda match: _SENTINEL_TO_TYPED[match.group()], cleaned)


def sanitize_markdown(text: str | None) -> str:
    """Sanitize markdown text by removing potentially dangerous HTML.

    This sanitizes any HTML that might be embedded in markdown content.
    The frontend is responsible for rendering the markdown to HTML.

    nh3 parses the markdown as HTML and re-serializes it, which would store every ``&``, ``<`` and ``>``
    as an entity (#1772). So when nh3 changed nothing but the escaping, the text is stored as typed. Otherwise
    (nh3 removed or rewrote markup) its output is stored, with only the escapes decoded that cannot form markup;
    ``&amp;``, ``&lt;`` and ``&gt;`` that the user typed stay as typed in both cases.

    Args:
        text: The markdown text to sanitize (can be None)

    Returns:
        Sanitized markdown string, or empty string if text is None
    """
    if not text:
        return ""

    # Form posts send CRLF and nh3 normalizes it: without this the "as typed" branch would never match them.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = sanitize_html(text)
    if html.unescape(cleaned) == html.unescape(text):
        return text
    return _sanitize_keeping_typed_entities(text)


logger = structlog.get_logger(__name__)

MAX_RENDER_MARKDOWN_CHARS = 50_000
MAX_MARKDOWN_TABLE_COLUMNS = 64
TRUNCATION_MARKER = "\n\n…"


def render_markdown(text: str | None) -> str:
    """Render markdown to HTML for internal use (emails, Telegram).

    This function is for backend-rendered content only (emails, notifications).
    API responses should return raw markdown for frontend rendering.

    The output is sanitized to prevent XSS attacks.

    Args:
        text: The markdown text to render (can be None)

    Returns:
        Sanitized HTML string, or empty string if text is None
    """
    if not text:
        return ""

    import markdown

    # ponytail: cap input so pathological tables can't make rendering quadratic; truncate, don't fail.
    if len(text) > MAX_RENDER_MARKDOWN_CHARS:
        logger.warning("render_markdown_truncated", original_length=len(text), limit=MAX_RENDER_MARKDOWN_CHARS)
        text = text[:MAX_RENDER_MARKDOWN_CHARS] + TRUNCATION_MARKER

    # The tables extension pads every row to the header width, so a wide header over many rows
    # multiplies out regardless of the char cap. Skip it when any line has an absurd column count.
    extensions = ["fenced_code"]
    if not any(line.count("|") > MAX_MARKDOWN_TABLE_COLUMNS for line in text.splitlines()):
        extensions.insert(0, "tables")

    # Render markdown to HTML
    html = markdown.markdown(
        text,
        extensions=extensions,
        output_format="html",
    )

    # Sanitize the output to ensure safety
    return sanitize_html(html)
