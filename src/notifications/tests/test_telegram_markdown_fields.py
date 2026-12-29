"""Markdown fields in Telegram messages (#1782).

The Telegram templates are markdown that ``render_markdown`` turns into HTML, sanitized again by nh3 and
``sanitize_for_telegram``. Stored markdown fields go into them unescaped (``|safe``): autoescaping them first showed
inline ``<strong>`` as text and escaped code spans twice (``&amp;amp;``). Plain-text fields stay autoescaped.
"""

import re
import typing as t
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import transaction

from accounts.models import RevelUser
from notifications.enums import NotificationType
from notifications.service.channels import telegram
from notifications.service.channels.telegram import TelegramChannel
from notifications.tests.test_template_registry_rendering import _make_notification, _sample_context

pytestmark = pytest.mark.django_db

# (notification type, markdown context key, extra context that makes the template show the key)
MARKDOWN_SLOTS: list[tuple[NotificationType, str, dict[str, t.Any]]] = [
    (NotificationType.EVENT_OPEN, "event_description", {}),
    (NotificationType.NEW_EVENT_FROM_FOLLOWED_ORG, "event_description", {}),
    (NotificationType.NEW_EVENT_FROM_FOLLOWED_SERIES, "event_description", {}),
    (NotificationType.ORG_ANNOUNCEMENT, "announcement_body", {}),
    (NotificationType.SUBSCRIPTION_RENEWAL_REMINDER, "payment_instructions", {"is_online": False}),
    (NotificationType.MEMBERSHIP_PAYMENT_REQUESTED, "payment_instructions", {}),
    (NotificationType.TICKET_CREATED, "manual_payment_instructions", {"ticket_status": "pending"}),
    (NotificationType.POTLUCK_ITEM_CREATED, "note", {}),
    (NotificationType.POTLUCK_ITEM_CREATED_AND_CLAIMED, "note", {}),
]
SLOT_IDS = [f"{notification_type.value}-{key}" for notification_type, key, _extra in MARKDOWN_SLOTS]


def _telegram_message(
    user: RevelUser, notification_type: NotificationType, key: str, value: str, extra: dict[str, t.Any]
) -> str:
    context = _sample_context(notification_type)
    for name, sample in context.items():
        if isinstance(sample, str) and name.endswith(("_start", "_end", "_at", "_date")):
            context[name] = "2030-01-01T10:00:00+00:00"
        elif isinstance(sample, str) and name.endswith("_id"):
            context[name] = str(uuid.uuid4())
    context.update(extra)
    context[key] = value
    notification = _make_notification(user, notification_type, context)
    # The template path must run: the fallback (notification.body) would make every assertion meaningless.
    with patch.object(telegram.logger, "warning", side_effect=AssertionError("telegram template fallback used")):
        return TelegramChannel()._format_telegram_message(notification)


@pytest.mark.parametrize(("notification_type", "key", "extra"), MARKDOWN_SLOTS, ids=SLOT_IDS)
def test_code_span_text_is_escaped_once(
    nonmember_user: RevelUser, notification_type: NotificationType, key: str, extra: dict[str, t.Any]
) -> None:
    """#1782: a code span shows ``a && b`` and ``1 < 2`` as typed (one escape level for Telegram's HTML)."""
    message = _telegram_message(nonmember_user, notification_type, key, "Run `a && b` and `1 < 2` now", extra)

    assert "<code>a &amp;&amp; b</code>" in message
    assert "<code>1 &lt; 2</code>" in message
    assert "&amp;amp;" not in message


@pytest.mark.parametrize(("notification_type", "key", "extra"), MARKDOWN_SLOTS, ids=SLOT_IDS)
def test_inline_strong_and_em_are_formatting(
    nonmember_user: RevelUser, notification_type: NotificationType, key: str, extra: dict[str, t.Any]
) -> None:
    """Inline ``<strong>``/``<em>`` stored in a markdown field render as bold/italic, not as literal tags."""
    message = _telegram_message(
        nonmember_user, notification_type, key, "a <strong>bold</strong> and <em>soft</em> **md**", extra
    )

    assert "<strong>bold</strong>" in message
    assert "<em>soft</em>" in message
    assert "<strong>md</strong>" in message
    assert "&lt;strong&gt;" not in message


ATTACKS = [
    "<script>alert(1)</script>",
    '<a href="https://example.com" onclick="alert(1)">x</a>',
    '<a href="javascript:alert(1)">x</a>',
    "[x](javascript:alert(1))",
    "<img src=x onerror=alert(1)>",
    "<div>boxed</div>",
    "<iframe src=https://example.com></iframe>",
]


@pytest.mark.parametrize(("notification_type", "key", "extra"), MARKDOWN_SLOTS, ids=SLOT_IDS)
def test_disallowed_html_is_removed(
    nonmember_user: RevelUser,
    notification_type: NotificationType,
    key: str,
    extra: dict[str, t.Any],
    subtests: pytest.Subtests,
) -> None:
    """Unescaped markdown is still sanitized: no script, event handler, javascript: link or unsupported tag."""
    assert ATTACKS
    for attack in ATTACKS:
        with subtests.test(attack=attack), transaction.atomic():
            message = _telegram_message(nonmember_user, notification_type, key, f"before {attack} after", extra).lower()

            for forbidden in ("<script", "onclick", "onerror", 'href="javascript', "<img", "<div", "<iframe"):
                assert forbidden not in message
            assert "before" in message
            assert "after" in message
            transaction.set_rollback(True)


def test_plain_text_field_stays_escaped(nonmember_user: RevelUser) -> None:
    """A plain-text field (the event location) is not markdown: its tags stay literal text."""
    message = _telegram_message(
        nonmember_user, NotificationType.EVENT_OPEN, "event_location", "<strong>Main hall</strong>", {}
    )

    assert "&lt;strong&gt;Main hall&lt;/strong&gt;" in message
    assert "<strong>Main hall</strong>" not in message


@pytest.mark.parametrize(
    "notification_type", [NotificationType.NEW_EVENT_FROM_FOLLOWED_ORG, NotificationType.NEW_EVENT_FROM_FOLLOWED_SERIES]
)
def test_word_cut_inside_a_tag_keeps_the_rest_of_the_message(
    nonmember_user: RevelUser, notification_type: NotificationType
) -> None:
    """The 50-word cut lands inside a quoted attribute or after an open tag: the template text after it is intact."""
    cut_in_quote = "word " * 47 + '<a href="https://example.com" title="one two three">link</a> tail'
    open_strong = "word " * 49 + "<strong>bold rest of it</strong> tail"
    for description in (cut_in_quote, open_strong):
        message = _telegram_message(nonmember_user, notification_type, "event_description", description, {})

        assert "word word" in message
        assert "<b>Event Details:</b>" in message
        assert message.count("<strong>") == message.count("</strong>") <= 1
        assert message.rstrip().endswith("</a>")
        assert "one two" not in message


_TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates" / "notifications" / "telegram"
_SAFE_VAR_RE = re.compile(r"\{\{\s*context\.(\w+)[^}]*\|safe\b[^}]*\}\}")


def test_only_markdown_slots_skip_autoescape() -> None:
    """``|safe`` is used exactly on the markdown slots listed above, never on a plain-text field."""
    texts = {path.stem: path.read_text() for path in _TEMPLATE_DIR.glob("*.md")}
    found = {(stem, key) for stem, text in texts.items() for key in _SAFE_VAR_RE.findall(text)}

    assert found == {(notification_type.value, key) for notification_type, key, _extra in MARKDOWN_SLOTS}
    # Every other way to skip autoescape is not used at all (a "|safe" outside a context variable included).
    for stem, text in texts.items():
        assert "autoescape" not in text, stem
        assert "safeseq" not in text, stem
        assert text.count("|safe") == sum(1 for key in _SAFE_VAR_RE.findall(text)), stem


_TELEGRAM_TAG_RE = re.compile(r'</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre)>|<a href="[^"<>]*">|</a>')


@pytest.mark.parametrize(
    "description",
    [
        '[x](https://example.org "a&quot;&gt;&lt;b&gt;")',
        '[x](https://example.org "say \\"hi\\" <b>")',
        '<a href="https://example.org" title="q &quot;x&quot; &lt;b&gt;">y</a> and &nbsp;&#39;text&#39;',
    ],
)
def test_link_title_with_quotes_keeps_the_message_well_formed(nonmember_user: RevelUser, description: str) -> None:
    """Telegram refuses a message whose tags it cannot parse: every tag is one it knows, with only a quoted href."""
    message = _telegram_message(nonmember_user, NotificationType.EVENT_OPEN, "event_description", description, {})

    tags = re.findall(r"<[^>]*>", message)
    assert all(_TELEGRAM_TAG_RE.fullmatch(tag) for tag in tags), tags
    for name in ("b", "strong", "i", "em", "code", "pre", "a"):
        assert len(re.findall(rf"<{name}[ >]", message)) == message.count(f"</{name}>"), name
    assert "title=" not in message
