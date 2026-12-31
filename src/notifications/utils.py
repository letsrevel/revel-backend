"""Utility functions for notification formatting."""

import html
import re
import typing as t
from datetime import datetime

import structlog
from django.contrib.humanize.templatetags.humanize import naturaltime
from django.utils import timezone, translation
from django.utils.dateformat import format as date_format
from django.utils.translation import pgettext

from events.utils import default_date_format
from events.utils.frontend_urls import frontend_base_url_for, frontend_base_url_for_domain

if t.TYPE_CHECKING:
    from events.models import Event

logger = structlog.get_logger(__name__)

ChannelType = t.Literal["email", "markdown", "telegram"]

# Brand primary (docs/brand-style-guide.md); mirrors the `a { color: … }` rule in
# common/templates/emails/base.html so inline styles don't override the brand token.
_HEARTY_PURPLE = "#8C3CDD"

_MARKDOWN_SPECIAL_CHARS = re.compile(r"([\[\]()\\`*_{}##+\-!|~>])")


def _escape_markdown(text: str) -> str:
    """Escape markdown special characters in text."""
    return _MARKDOWN_SPECIAL_CHARS.sub(r"\\\1", text)


# Inline markup that can turn a user-supplied name into a link or emphasis (#1719). A narrow set on
# purpose: every escaped character is a backslash in the digest plain-text copy (see digest.py).
_NAME_MARKUP_CHARS = re.compile(r"([\\`*_\[\]])")
_NAME_MARKUP_CHARS_GFM = re.compile(r"([\\`*_\[\]~])")  # in-app markdown is GFM: ``~~x~~`` strikes through


_NAME_KEY_SUFFIXES = ("_name", "_names")
# Other user text that must stay literal: ``update_message`` is built from old/new names by the event-updated
# signal, ``ticket_note`` and ``rsvp_note`` are the notes of attendees.
_NAME_KEYS = frozenset({"update_message", "ticket_note", "rsvp_note"})


def escape_name_markup(text: str, *, gfm: bool = False) -> str:
    """Escape the inline markdown of a user-supplied name so it renders as literal text."""
    return (_NAME_MARKUP_CHARS_GFM if gfm else _NAME_MARKUP_CHARS).sub(r"\\\1", text)


# A code span: an unescaped run of backticks, up to the next run of the same length.
# It starts at the beginning of a run (not inside one) and stops at a blank line, like CommonMark.
_CODE_SPAN = re.compile(r"(?<![\\`])(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\1(?!`)", re.DOTALL)


def map_outside_code_spans(text: str, fn: t.Callable[[str], str]) -> str:
    """Apply ``fn`` to ``text`` except inside markdown code spans, where backslashes are literal."""
    parts: list[str] = []
    pos = 0
    for match in _CODE_SPAN.finditer(text):
        parts.append(fn(text[pos : match.start()]))
        parts.append(match.group())
        pos = match.end()
    parts.append(fn(text[pos:]))
    return "".join(parts)


def drop_gfm_tilde_escape(text: str) -> str:
    """Remove the GFM-only tilde name escape for Python-Markdown (no strikethrough), keeping code spans."""
    return map_outside_code_spans(text, lambda chunk: chunk.replace("\\~", "~"))


_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_MARKUP_ENTITIES = {"<": "&lt;", ">": "&gt;"}


def decode_entities(text: str, *, keep_amp: bool = False) -> str:
    """Decode HTML entities (``&nbsp;``, ``&#39;``, ``&amp;``, ...) into characters for a non-HTML channel.

    ``<`` and ``>`` stay escaped, so decoding never creates markup. With ``keep_amp`` a decoded ``&``
    also stays ``&amp;`` (Telegram HTML parse mode needs it). Unknown entities are left as they are.
    """

    def decode(match: re.Match[str]) -> str:
        char = html.unescape(match.group())
        if char == match.group():
            return char
        if char == "&" and keep_amp:
            return "&amp;"
        return _MARKUP_ENTITIES.get(char, char)

    return _ENTITY.sub(decode, text)


def literal_name_context(context: dict[str, t.Any], *, gfm: bool = False) -> dict[str, t.Any]:
    """Return a copy of ``context`` whose name values are safe to place in a markdown template.

    Covers every key ending in ``_name`` or ``_names`` (organization, event, tier, user display names,
    ...), and the keys in ``_NAME_KEYS``. HTML special characters are left to the template's autoescape.
    """

    def escape(value: t.Any) -> t.Any:
        if isinstance(value, str):
            return escape_name_markup(value, gfm=gfm)
        if isinstance(value, list):
            return [escape(item) for item in value]
        return value

    def walk(value: t.Any) -> t.Any:
        if isinstance(value, dict):
            return {
                key: escape(item) if key.endswith(_NAME_KEY_SUFFIXES) or key in _NAME_KEYS else walk(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return t.cast(dict[str, t.Any], walk(context))


TELEGRAM_MESSAGE_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024


def format_datetime(
    dt: datetime | str,
    format_type: t.Literal["full", "short"] = "full",
) -> str:
    """Format a datetime for display in notifications.

    Args:
        dt: Datetime object or ISO format string
        format_type: "full" for verbose format, "short" for concise format

    Returns:
        Formatted datetime string with timezone

    Examples (English; other languages follow their locale's format):
        full: "Friday, 14 November 2025 at 18:30 CET"
        short: "14 Nov 2025 at 18:30"
    """
    # Parse string to datetime if needed
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)

    # Ensure timezone awareness
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)

    # Use the datetime's timezone; the format is translated for the active language.
    if format_type == "full":
        # English: "Friday, 14 November 2025 at 18:30 CET"
        return date_format(dt, default_date_format())
    # English: "14 Nov 2025 at 18:30"
    return date_format(dt, _short_datetime_format())


def _short_datetime_format() -> str:
    """The translated short datetime format (English: "14 Nov 2025 at 18:30")."""
    return pgettext("short datetime format", "j M Y \\a\\t H:i")


def _resolve_base_url(base_url: str | None) -> str:
    """Return ``base_url`` or, when None, the platform frontend origin."""
    from common.models import SiteSettings

    return base_url if base_url is not None else SiteSettings.get_solo().frontend_base_url


def format_org_signature(
    org_name: str,
    org_slug: str,
    channel: ChannelType = "markdown",
    include_logo: bool = False,
    logo_url: str | None = None,
    base_url: str | None = None,
) -> str:
    """Format organization signature with optional logo and link.

    Args:
        org_name: Organization name
        org_slug: Organization slug for URL
        channel: Output channel type (email, markdown, telegram)
        include_logo: Whether to include logo (email only)
        logo_url: URL to organization logo (required if include_logo=True)
        base_url: Frontend origin for the link (the org's tenant origin when it has an
            active custom domain); defaults to the platform ``frontend_base_url``

    Returns:
        Formatted organization signature

    Examples:
        email: <div><a href="...">Org Name</a></div>
        markdown: [Org Name](https://...)
        telegram: Same as markdown (will be converted to HTML)
    """
    org_url = f"{_resolve_base_url(base_url)}/org/{org_slug}"

    if channel == "email":
        # HTML format for email
        safe_name = html.escape(org_name)
        logo_html = ""
        if include_logo and logo_url:
            logo_style = "height: 32px; margin-right: 8px; vertical-align: middle;"
            logo_html = f'<img src="{html.escape(logo_url)}" alt="{safe_name}" style="{logo_style}">'

        link_style = f"color: {_HEARTY_PURPLE}; text-decoration: none;"
        escaped_url = html.escape(org_url)
        return f'<p style="margin: 0;">{logo_html}<a href="{escaped_url}" style="{link_style}">{safe_name}</a></p>'

    # Markdown format for in-app and telegram
    safe_name = _escape_markdown(org_name)
    return f"[{safe_name}]({org_url})"


def format_event_link(
    event_name: str,
    event_id: str,
    channel: ChannelType = "markdown",
    button: bool = False,
    base_url: str | None = None,
) -> str:
    """Format event link for notifications.

    Args:
        event_name: Event name for link text
        event_id: Event ID for URL
        channel: Output channel type
        button: Whether to format as a button (email only)
        base_url: Frontend origin for the link (the org's tenant origin when it has an
            active custom domain); defaults to the platform ``frontend_base_url``

    Returns:
        Formatted event link

    Examples:
        email button: <a href="..." class="button">View Event</a>
        email link: <a href="...">Event Name</a>
        markdown: [Event Name](https://...)
    """
    event_url = f"{_resolve_base_url(base_url)}/events/{event_id}"

    if channel == "email":
        if button:
            # Solid-purple fallback for clients that strip <style>; the .button class in
            # emails/base.html upgrades this to the vertical brand gradient where supported.
            button_style = (
                f"display: inline-block; padding: 12px 24px; background: {_HEARTY_PURPLE}; "
                "color: white; text-decoration: none; border-radius: 4px; margin: 10px 0;"
            )
            return f'<a href="{event_url}" class="button" style="{button_style}">View Event Details</a>'
        link_style = f"color: {_HEARTY_PURPLE}; text-decoration: none;"
        safe_name = html.escape(event_name)
        return f'<a href="{event_url}" style="{link_style}">{safe_name}</a>'

    # Markdown format
    safe_name = _escape_markdown(event_name)
    return f"[{safe_name}]({event_url})"


# A tag whose attribute values are double-quoted (nh3 output): a ">" inside quotes does not end it.
_TAG_RE = re.compile(r'(<[^<>"]*(?:"[^"]*"[^<>"]*)*>)')
_TELEGRAM_LINK_RE = re.compile(r'<a((?:\s+[\w-]+(?:="[^"]*")?)*)\s*>')
_HREF_RE = re.compile(r'\shref="[^"]*"')


def _link_with_href_only(match: re.Match[str]) -> str:
    href = _HREF_RE.search(match.group(1))
    return f"<a{href.group() if href else ''}>"


def sanitize_for_telegram(content_html: str) -> str:
    """Sanitize HTML for Telegram's HTML parser.

    Telegram only supports a limited subset of HTML tags:
    <b>, <strong>, <i>, <em>, <u>, <ins>, <s>, <strike>, <del>, <code>, <pre>, <a>

    This function converts or removes unsupported tags.

    Args:
        content_html: HTML or text string to sanitize for Telegram

    Returns:
        Telegram-compatible HTML string
    """
    # Remove unsupported tags but keep their content
    # Headers -> bold
    result = re.sub(r"<h[1-6]>(.*?)</h[1-6]>", r"<b>\1</b>", content_html, flags=re.DOTALL)

    # Paragraphs -> newlines
    result = re.sub(r"<p>(.*?)</p>", r"\1\n", result, flags=re.DOTALL)

    # Line breaks
    result = result.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")

    # Lists -> text with bullets/numbers
    # Unordered lists
    result = re.sub(r"<ul>(.*?)</ul>", r"\1", result, flags=re.DOTALL)
    result = re.sub(r"<li>(.*?)</li>", r"• \1\n", result, flags=re.DOTALL)

    # Ordered lists (simple conversion - won't be perfect)
    result = re.sub(r"<ol>(.*?)</ol>", r"\1", result, flags=re.DOTALL)

    # Blockquotes -> just keep content
    result = re.sub(r"<blockquote>(.*?)</blockquote>", r"\1", result, flags=re.DOTALL)

    # Horizontal rule
    result = result.replace("<hr>", "\n---\n").replace("<hr/>", "\n---\n").replace("<hr />", "\n---\n")

    # Remove any remaining unsupported tags (tables, divs, etc.)
    # Keep only supported tags: b, strong, i, em, u, ins, s, strike, del, code, pre, a
    result = re.sub(r"<(?!/?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a)\b)[^>]+>", "", result)

    # Clean up excessive newlines
    result = re.sub(r"\n{3,}", "\n\n", result)

    # Telegram reads only href on a link: drop the other attributes (title, rel) and the escapes they hold.
    result = _TELEGRAM_LINK_RE.sub(_link_with_href_only, result)

    # Telegram knows only &lt; &gt; &amp; &quot;: decode every other entity (&nbsp;, &#39;, ...), in text only.
    # Inside a tag, a decoded &quot; would end the attribute value and Telegram would refuse the message.
    result = "".join(
        part if _TAG_RE.fullmatch(part) else decode_entities(part, keep_amp=True) for part in _TAG_RE.split(result)
    )

    # Strip leading/trailing whitespace
    result = result.strip()

    return result


def _find_safe_cut_point(text: str, target: int) -> int:
    """Find the last position in *text* (up to *target*) that is outside an HTML tag or entity.

    Args:
        text: The HTML string to scan.
        target: Maximum character index to consider.

    Returns:
        A safe cut index (never lands inside ``<…>`` or ``&…;``).
    """
    in_tag = False
    in_entity = False
    safe_cut = 0

    for i, ch in enumerate(text[:target]):
        if ch == "<":
            in_tag = True
        elif ch == ">" and in_tag:
            in_tag = False
        elif ch == "&" and not in_tag:
            in_entity = True
        elif ch == ";" and in_entity:
            in_entity = False

        if not in_tag and not in_entity:
            safe_cut = i + 1

    return safe_cut or target


_TELEGRAM_SUPPORTED_TAGS = frozenset({"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a"})


def _close_unclosed_tags(html_fragment: str) -> str:
    """Return closing markup for any Telegram-supported tags opened but not closed.

    Only tags that Telegram's HTML parser recognises are emitted; injecting
    unsupported closing tags (e.g. ``</li>``, ``</br>``) would cause Telegram
    to reject or mis-parse the entire message.

    Tags are closed in reverse (innermost-first) order.

    Args:
        html_fragment: A possibly-truncated HTML string.

    Returns:
        A string of closing tags, e.g. ``"</i></b>"``.
    """
    tag_iter = re.finditer(r"<(/?)(\w+)(?:\s[^>]*)?>", html_fragment)
    stack: list[str] = []

    for match in tag_iter:
        is_close = match.group(1) == "/"
        tag = match.group(2).lower()
        if tag not in _TELEGRAM_SUPPORTED_TAGS:
            continue
        if not is_close:
            stack.append(tag)
            continue

        for i in range(len(stack) - 1, -1, -1):
            if stack[i] == tag:
                stack.pop(i)
                break

    return "".join(f"</{tag}>" for tag in reversed(stack))


def truncate_telegram_html(message: str, max_length: int, suffix: str) -> str:
    """Truncate an HTML message to fit within a character limit.

    Safely truncates without breaking HTML tags or entities, then closes
    any unclosed tags so Telegram's parser accepts the result.

    Args:
        message: The HTML message to truncate.
        max_length: Maximum allowed length (e.g. 4096 or 1024).
        suffix: Text appended after truncation (e.g. a "Read more" link).

    Returns:
        The original message if it fits, otherwise a truncated version
        with the suffix appended and all HTML tags properly closed.
    """
    if len(message) <= max_length:
        return message

    target = max_length - len(suffix)
    if target <= 0:
        return suffix[:max_length]

    cut = _find_safe_cut_point(message, target)
    truncated = message[:cut]
    closing_markup = _close_unclosed_tags(truncated)
    result = truncated + closing_markup + suffix

    # If closing tags pushed us over the limit, shorten and retry once.
    if len(result) > max_length:
        overshoot = len(result) - max_length
        cut = _find_safe_cut_point(message, max(0, cut - overshoot))
        truncated = message[:cut]
        closing_markup = _close_unclosed_tags(truncated)
        result = truncated + closing_markup + suffix

    return result


# ponytail: email links may be up to ORG_LINK_TTL seconds stale after a custom-domain status
# change or a kill-switch flip. Upgrade path: invalidate ``org_link:v1:<org_id>`` from
# ``custom_domain_service`` on domain status / ``custom_domain_enabled`` changes.
ORG_LINK_TTL = 60
_ORG_LINK_CACHE_KEY = "org_link:v1:{org_id}"


class _OrgLinkInfo(t.TypedDict):
    """What enrichment needs from an organization: its id, logo presence and custom-domain state."""

    id: str
    has_logo: bool
    custom_domain: str | None
    custom_domain_enabled: bool


def _context_org_link_info(context: dict[str, t.Any]) -> _OrgLinkInfo | None:
    """Return the organization facts a notification context needs (cached, fail-open).

    Identifies the org by ``organization_id`` when present, else by ``organization_slug``.
    An id lookup is cached per organization for ``ORG_LINK_TTL`` seconds so a bulk send
    (several rendered bodies per recipient) costs one query instead of one per body; a
    slug-only context always reads the DB. Cache failures degrade to the DB lookup.

    Args:
        context: Raw notification context dict.

    Returns:
        The organization info, or None when the context names none or it no longer exists.
    """
    from django.core.cache import cache

    from events.models import Organization

    key: str | None = None
    if organization_id := context.get("organization_id"):
        lookup = {"id": organization_id}
        key = _ORG_LINK_CACHE_KEY.format(org_id=organization_id)
        try:
            cached: _OrgLinkInfo | None = cache.get(key)
        except Exception:
            logger.warning("org_link_cache_get_failed", exc_info=True)
            cached = None
        if cached is not None:
            return cached
    elif organization_slug := context.get("organization_slug"):
        lookup = {"slug": organization_slug}
    else:
        return None
    org = (
        Organization.objects.only("id", "logo", "logo_thumbnail", "custom_domain", "custom_domain_enabled")
        .filter(**lookup)
        .first()
    )
    if org is None:
        return None
    info = _OrgLinkInfo(
        id=str(org.id),
        has_logo=bool(org.logo_thumbnail or org.logo),
        custom_domain=org.custom_domain,
        custom_domain_enabled=org.custom_domain_enabled,
    )
    if key is not None:
        try:
            cache.set(key, info, ORG_LINK_TTL)
        except Exception:
            logger.warning("org_link_cache_set_failed", exc_info=True)
    return info


def _org_logo_absolute_url(info: _OrgLinkInfo | None) -> str | None:
    """Return the absolute URL of an organization's logo, or None when it has no logo.

    Points at the stable ``/api/organizations/{id}/logo`` endpoint (the same indirection
    the Google Wallet links use): raw media URLs die when a logo is replaced, and emails
    live on. That endpoint serves the thumbnail, falling back to the logo.

    Args:
        info: The organization facts from :func:`_context_org_link_info`, or None.

    Returns:
        Absolute logo URL, or None when the org is missing or has no logo.
    """
    from django.conf import settings
    from django.urls import reverse

    if info is None or not info["has_logo"]:
        return None
    path = reverse("api:organization_logo", kwargs={"organization_id": info["id"]})
    return f"{settings.BASE_URL.rstrip('/')}{path}"


def _base_url_for_info(info: _OrgLinkInfo | None) -> str:
    """Return the frontend origin for the organization facts (platform when None)."""
    if info is None:
        return frontend_base_url_for(None)
    return frontend_base_url_for_domain(info["custom_domain"], info["custom_domain_enabled"])


def _add_org_fields(enriched: dict[str, t.Any], org: t.Callable[[], _OrgLinkInfo | None]) -> None:
    """Add the organization signature, logo URL and ``organization_url`` to ``enriched``.

    Args:
        enriched: The context being enriched (mutated in place).
        org: Lazy accessor for the context's organization facts (memoized by the caller).
    """
    # Unless the caller supplied a logo URL (an explicit empty value opts out).
    if "organization_logo_url" not in enriched:
        logo_url = _org_logo_absolute_url(org())
        if logo_url:
            enriched["organization_logo_url"] = logo_url
    org_logo_url = enriched.get("organization_logo_url")
    base_url = _base_url_for_info(org())

    # HTML version with optional logo (for email)
    enriched["org_signature_html"] = format_org_signature(
        enriched["organization_name"],
        enriched["organization_slug"],
        channel="email",
        include_logo=bool(org_logo_url),
        logo_url=org_logo_url,
        base_url=base_url,
    )

    # Markdown version (for in-app and telegram)
    enriched["org_signature_md"] = format_org_signature(
        enriched["organization_name"],
        enriched["organization_slug"],
        channel="markdown",
        base_url=base_url,
    )

    # Also create direct org URL
    enriched["organization_url"] = f"{base_url}/org/{enriched['organization_slug']}"


def _add_event_fields(enriched: dict[str, t.Any], base_url: str) -> None:
    """Add ``event_url`` and the email/markdown event links to ``enriched``.

    Args:
        enriched: The context being enriched (mutated in place).
        base_url: Frontend origin for the links (tenant origin or platform).
    """
    event_name, event_id = enriched["event_name"], enriched["event_id"]
    enriched["event_url"] = f"{base_url}/events/{event_id}"
    enriched["event_button_html"] = format_event_link(
        event_name, event_id, channel="email", button=True, base_url=base_url
    )
    enriched["event_link_html"] = format_event_link(
        event_name, event_id, channel="email", button=False, base_url=base_url
    )
    enriched["event_link_md"] = format_event_link(event_name, event_id, channel="markdown", base_url=base_url)


def _render_event_date_keys(enriched: dict[str, t.Any], field: str, value: datetime | None, event: "Event") -> None:
    """Overwrite ``{field}_formatted`` / ``{field}_short`` (when present) from ``value`` in the event's timezone."""
    from events.utils import format_event_datetime

    if not value:
        return
    if f"{field}_formatted" in enriched:
        enriched[f"{field}_formatted"] = format_event_datetime(value, event)
    if f"{field}_short" in enriched:
        enriched[f"{field}_short"] = format_event_datetime(value, event, fmt=_short_datetime_format())


def _localise_event_dates(enriched: dict[str, t.Any]) -> None:
    """Re-render the producer's pre-baked event dates under the active (recipient) language.

    Producers bake ``event_start_formatted`` & co. with ``format_event_datetime`` in *their*
    language at creation time. Called inside ``translation.override(user_language)``, this
    overrides those keys and their ``*_short`` siblings (only the ones the context already
    carries, including ones the UTC fallback loop just added) using the event's own
    timezone, so the event-timezone guarantee is kept. When the event no longer exists the
    producer's values are left untouched.

    Args:
        enriched: The enriched context, mutated in place.
    """
    from events.models import Event
    from events.utils import format_event_datetime

    if not (event_id := enriched.get("event_id")):
        return
    expires_at = enriched.get("expires_at")
    wants_expiry = bool(expires_at) and ("expires_at_formatted" in enriched or "time_remaining_formatted" in enriched)
    event_keys = [f"{field}_{kind}" for field in ("event_start", "event_end") for kind in ("formatted", "short")]
    wants_event = any(key in enriched for key in event_keys)
    if not (wants_event or wants_expiry):
        return
    event = (
        Event.objects.select_related("city")
        .only("start", "end", "is_open_ended", "city__timezone")
        .filter(pk=event_id)
        .first()
    )
    if event is None:
        return
    if event.is_open_ended:
        # Rows stored before #1722 still carry an end; never re-render the internal horizon.
        for key in ("event_end", *(f"event_end_{kind}" for kind in ("formatted", "short"))):
            enriched.pop(key, None)
    for field, value in (("event_start", event.start), ("event_end", None if event.is_open_ended else event.end)):
        _render_event_date_keys(enriched, field, value, event)
    if wants_expiry:
        expires = datetime.fromisoformat(str(expires_at))
        if "expires_at_formatted" in enriched:
            enriched["expires_at_formatted"] = format_event_datetime(expires, event)
        if "time_remaining_formatted" in enriched:
            enriched["time_remaining_formatted"] = str(naturaltime(expires))


def get_formatted_context_for_template(
    context: dict[str, t.Any],
    user_language: str = "en",
) -> dict[str, t.Any]:
    """Prepare context for template rendering with formatted dates and links.

    This function takes the raw notification context and enriches it with:
    - Formatted datetime strings
    - Organization signature (HTML and markdown), plus ``organization_logo_url``
      when the organization has a logo
    - Event links

    Links follow the organization's frontend origin (its active custom domain when it
    has one, else the platform). The organization is identified by ``organization_id`` or
    ``organization_slug`` in the context and looked up lazily (cached 60s by id, see
    :func:`_context_org_link_info`), serving both the logo and the origin.

    Args:
        context: Raw notification context dict
        user_language: User's preferred language for date formatting

    Returns:
        Enriched context dict with formatted fields
    """
    # Create a copy to avoid mutating the original
    enriched = context.copy()

    # Activate user's language for formatting
    with translation.override(user_language):
        # Format all datetime fields
        datetime_fields = [
            "event_start",
            "event_end",
            "rsvp_created_at",
            "ticket_created_at",
            "invitation_expires_at",
        ]

        for field in datetime_fields:
            if field in enriched and enriched[field]:
                # Only add formatted versions if neither formatted nor short versions exist.
                # Pre-formatted values use event timezone; reformatting from the raw ISO string
                # (which may be in UTC) could lose the correct event timezone and lead to
                # inconsistencies between *_formatted and *_short. Event dates are re-rendered
                # in the recipient's language by ``_localise_event_dates`` (still in the event's
                # timezone) below.
                formatted_key = f"{field}_formatted"
                short_key = f"{field}_short"
                if formatted_key not in enriched and short_key not in enriched:
                    enriched[formatted_key] = format_datetime(enriched[field], format_type="full")
                    enriched[short_key] = format_datetime(enriched[field], format_type="short")

        _localise_event_dates(enriched)

        # One lazy org lookup per call (itself cached across calls by org id): it serves
        # the logo and the tenant origin for every link.
        org_cache: list[_OrgLinkInfo | None] = []

        def org() -> _OrgLinkInfo | None:
            if not org_cache:
                org_cache.append(_context_org_link_info(enriched))
            return org_cache[0]

        if "organization_name" in enriched and "organization_slug" in enriched:
            _add_org_fields(enriched, org)
        if "event_name" in enriched and "event_id" in enriched:
            _add_event_fields(enriched, _base_url_for_info(org()))

    return enriched
