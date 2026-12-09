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


# --- #1781: keep code and autolinks as typed -------------------------------------------------------------------
# nh3 reads markdown as HTML, so it strips "<div>" written in a code span and removes "<https://x>" autolinks. The
# fast path below stores such text unchanged, but only when every condition holds that makes the stored text render
# the same in CommonMark and in marked (GFM): then every "<" that starts a tag is inside a code span, a fenced code
# block or an autolink, which a renderer escapes. When any condition fails, the whole text takes the normal path.
# ponytail: all-or-nothing; a text with a raw tag (e.g. <strong>), a link title, a reference definition or an
# indented/containerized fence keeps today's behaviour. Relax one condition at a time, each with attack tests.
_MASK = "\ue010"  # stands in for a code span, fence or autolink when nh3 checks the rest
# The mask and the typed-entity stand-ins, plus control and separator characters on which Python and JavaScript
# disagree about whitespace (Python's str.split() and \s split on U+001C-U+001F and U+0085, JS does not): without
# them, Python never sees a word boundary that marked does not.
_FAST_PATH_FORBIDDEN_CHARS_RE = re.compile("[\ue000-\ue002\ue010\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff]")
_FENCE_MARK_RE = re.compile(r"```|~~~")
_FENCE_LINE_RE = re.compile(r"(```|~~~)[\w+-]*")
_SIMPLE_LINK_RE = re.compile(r"\]\([^\s()<>`\"'\\]*\)")
_URL_AUTOLINK_RE = re.compile(r"<(?:https?://|mailto:)[^\s<>`|\"'\\]*>", re.IGNORECASE)
_EMAIL_AUTOLINK_RE = re.compile(
    r"<[A-Za-z0-9._%+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+>"
)
_BACKTICK_RUN_RE = re.compile(r"`+")
_URL_START_RE = re.compile(r"://|www\.", re.IGNORECASE)
_LIVE_LT_RE = re.compile(r"<(?![ \t\n]|$)")  # "<" and whitespace starts nothing in CommonMark or marked
_OTHER_ENTITY_RE = re.compile(r"&(?:#|(?!(?:amp|lt|gt);)[A-Za-z][A-Za-z0-9]*;)")


def _mask_fences(lines: list[str]) -> list[str] | None:
    """Replace each fenced code block by the mask; ``None`` if any fence marker is not a plain column-0 fence."""
    out: list[str] = []
    opener: str | None = None
    for line in lines:
        if _FENCE_MARK_RE.search(line):
            if not _FENCE_LINE_RE.fullmatch(line):
                return None  # indented, inside a container, longer than 3, odd info string, or mid-line
            if opener is None:
                opener = line[:3]
                out.append(_MASK)
            elif line == opener:
                opener = None
            else:
                return None  # a closer must repeat the opener's characters and have no info string
        elif opener is None:
            out.append(line)
    return None if opener is not None else out


def _url_runs_into_backtick(word: str) -> bool:
    """True when a "`" follows "://" or "www." in one word: marked's bare-URL link would take the backtick.

    One linear search on the word itself (a regex from every "://" of a long line is quadratic, and indices taken
    from ``word.lower()`` do not map back: some characters change length when lowercased).
    """
    start = _URL_START_RE.search(word)
    return start is not None and "`" in word[start.start() :]


def _mask_code_spans(line: str) -> str | None:
    """Replace autolinks and code spans of one line by the mask; ``None`` if a backtick run does not pair."""
    line = _EMAIL_AUTOLINK_RE.sub(_MASK, _URL_AUTOLINK_RE.sub(_MASK, line))
    if any(_url_runs_into_backtick(word) for word in line.split()):
        return None
    out: list[str] = []
    runs = list(_BACKTICK_RUN_RE.finditer(line))
    pos = index = 0
    while index < len(runs):
        opener = runs[index]
        closer_index = next(
            (j for j in range(index + 1, len(runs)) if len(runs[j].group()) == len(opener.group())), None
        )
        if closer_index is None:
            return None  # an unpaired run would make CommonMark pair the backticks differently
        closer = runs[closer_index]
        if "|" in line[opener.end() : closer.start()]:
            return None  # GFM splits table cells on "|" before it reads code spans
        out.append(line[pos : opener.start()])
        out.append(_MASK)
        pos = closer.end()
        index = closer_index + 1
    out.append(line[pos:])
    return "".join(out)


def _masked_code_and_autolinks(text: str) -> str | None:
    """The text with its code spans, fenced code blocks and autolinks masked, or ``None`` if the fast path is off."""
    if _FAST_PATH_FORBIDDEN_CHARS_RE.search(text) or "]:" in text or "\\`" in text:
        return None
    if any(not _SIMPLE_LINK_RE.match(text, match.start()) for match in re.finditer(r"\]\(", text)):
        return None
    lines = _mask_fences(text.split("\n"))
    if lines is None:
        return None
    masked_lines: list[str] = []
    for line in lines:
        masked = _mask_code_spans(line)
        if masked is None:
            return None
        masked_lines.append(masked)
    return "\n".join(masked_lines)


def _keeps_code_as_typed(text: str) -> bool:
    """True when the text can be stored as typed: outside its code and autolinks it is plain, nh3-stable text."""
    masked = _masked_code_and_autolinks(text)
    # A "<" left outside the masks could start an autolink or tag that pairs backticks differently: off. Only a
    # "<" followed by whitespace is safe ("1 < 2"): an autolink or tag needs a non-space character right after it.
    if masked is None or _LIVE_LT_RE.search(masked) or _OTHER_ENTITY_RE.search(masked):
        return False
    return sanitize_markdown_strict(masked) == masked


def sanitize_markdown_strict(text: str) -> str:
    """``sanitize_markdown`` without the #1781 fast path: nh3, then the text as typed when only escaping changed."""
    cleaned = sanitize_html(text)
    if html.unescape(cleaned) == html.unescape(text):
        return text
    return _sanitize_keeping_typed_entities(text)


def sanitize_markdown(text: str | None) -> str:
    """Sanitize markdown text by removing potentially dangerous HTML.

    This sanitizes any HTML that might be embedded in markdown content.
    The frontend is responsible for rendering the markdown to HTML.

    nh3 parses the markdown as HTML and re-serializes it, which would store every ``&``, ``<`` and ``>``
    as an entity (#1772). So when nh3 changed nothing but the escaping, the text is stored as typed. Otherwise
    (nh3 removed or rewrote markup) its output is stored, with only the escapes decoded that cannot form markup;
    ``&amp;``, ``&lt;`` and ``&gt;`` that the user typed stay as typed in both cases.

    Code spans, fenced code blocks and autolinks are kept as typed (#1781) when the rest of the text is plain text
    that nh3 does not change and the conditions in ``_masked_code_and_autolinks`` hold. Otherwise the whole text
    takes the path above, so HTML outside code is always removed.

    Args:
        text: The markdown text to sanitize (can be None)

    Returns:
        Sanitized markdown string, or empty string if text is None
    """
    if not text:
        return ""

    # Form posts send CRLF and nh3 normalizes it: without this the "as typed" branch would never match them.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if _keeps_code_as_typed(text):
        return text
    return sanitize_markdown_strict(text)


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
