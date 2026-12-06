"""User-supplied names render as literal text in every channel (#1719)."""

import typing as t
import uuid

import pytest

from accounts.models import RevelUser
from common.sanitizers import render_markdown
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.digest import _unescape_groups
from notifications.service.templates.registry import get_template
from notifications.tests.test_template_registry_rendering import _sample_context

pytestmark = pytest.mark.django_db

LINK = "[click](https://example.com)"
BOLD = "**bold**"
RAW_HTML = "<b>raw</b>"


def _notification(user: RevelUser, name: str) -> Notification:
    context = _sample_context(NotificationType.EVENT_OPEN)
    context.update(
        {
            "event_id": str(uuid.uuid4()),
            "organization_id": str(uuid.uuid4()),
            "event_name": name,
            "organization_name": name,
            "event_start": "2030-01-01T10:00:00+00:00",
        }
    )
    return Notification.objects.create(user=user, notification_type=NotificationType.EVENT_OPEN, context=context)


# What each payload would turn into if it were interpreted instead of shown.
FORBIDDEN = {LINK: 'href="https://example.com', BOLD: "<strong>bold</strong>", RAW_HTML: "<b>raw</b>"}


def _assert_literal(html: str, payload: str) -> None:
    assert FORBIDDEN[payload] not in html


@pytest.mark.parametrize("payload", [LINK, BOLD, RAW_HTML])
def test_telegram_body_is_literal(nonmember_user: RevelUser, payload: str) -> None:
    body = get_template(NotificationType.EVENT_OPEN).get_telegram_body(_notification(nonmember_user, payload))

    _assert_literal(render_markdown(body), payload)


@pytest.mark.parametrize("payload", [LINK, BOLD, RAW_HTML])
def test_in_app_body_is_literal(nonmember_user: RevelUser, payload: str) -> None:
    body = get_template(NotificationType.EVENT_OPEN).get_in_app_body(_notification(nonmember_user, payload))

    _assert_literal(render_markdown(body), payload)


@pytest.mark.parametrize("payload", [LINK, BOLD, RAW_HTML])
def test_email_is_literal(nonmember_user: RevelUser, payload: str) -> None:
    template = get_template(NotificationType.EVENT_OPEN)
    notification = _notification(nonmember_user, payload)

    html = template.get_email_html_body(notification) or ""
    text = template.get_email_text_body(notification)

    _assert_literal(html, payload)
    assert '<a href="https://example.com' not in html
    assert payload in text or payload.replace("<", "&lt;") in text  # text part is autoescape-off: literal


def test_literal_text_survives_rendering(nonmember_user: RevelUser) -> None:
    """The name is still visible, not dropped."""
    body = get_template(NotificationType.EVENT_OPEN).get_telegram_body(_notification(nonmember_user, BOLD))

    assert "**bold**" in render_markdown(body)


def test_plain_name_is_unchanged(nonmember_user: RevelUser) -> None:
    body = get_template(NotificationType.EVENT_OPEN).get_in_app_body(_notification(nonmember_user, "Summer Party"))

    assert "Summer Party" in body
    assert "\\" not in body


def test_digest_plain_text_drops_the_name_escapes() -> None:
    groups: t.Any = [{"notifications": [{"body": r"\*\*bold\*\* and \[x\]"}]}]

    assert _unescape_groups(groups)[0]["notifications"][0]["body"] == "**bold** and [x]"


def test_names_inside_list_items_are_escaped() -> None:
    """Staff notifications list names in dicts (``items``, ``candidates``); the buyer name is attendee-supplied."""
    from notifications.utils import literal_name_context

    context = {"items": [{"event_name": LINK, "buyer_name": BOLD, "amount": "**5**"}], "title": "**t**"}

    result = literal_name_context(context)

    assert result["items"][0]["buyer_name"] == r"\*\*bold\*\*"
    assert result["items"][0]["event_name"].startswith("\\[click\\]")
    assert result["items"][0]["amount"] == "**5**"  # only name keys are touched
    assert result["title"] == "**t**"


def test_event_update_message_is_literal() -> None:
    from notifications.utils import literal_name_context

    result = literal_name_context({"update_message": f"Name: old → {LINK}"})

    assert "](" not in result["update_message"].replace("\\]", "").replace("\\[", "")
    assert render_markdown(result["update_message"]).count("<a ") == 0


def test_in_app_strikethrough_is_literal(nonmember_user: RevelUser) -> None:
    from notifications.utils import escape_name_markup

    assert "<del>" not in render_markdown(escape_name_markup("~~struck~~", gfm=True))
    assert escape_name_markup("a ~ b") == "a ~ b"  # plain markdown has no strikethrough


def test_digest_html_does_not_show_the_gfm_tilde_escape() -> None:
    from notifications.service.digest import _drop_tilde_escape

    groups: t.Any = [{"notifications": [{"body": r"Rock \~ Roll \*x\*"}]}]

    body = _drop_tilde_escape(groups)[0]["notifications"][0]["body"]

    assert body == r"Rock ~ Roll \*x\*"


def test_digest_keeps_literal_backslashes_inside_code_spans() -> None:
    """Instruction text is not name-escaped: `acct\\_01` and `C:\\~archive` keep their backslash (review)."""
    from notifications.service.digest import _drop_tilde_escape, _unescape_groups

    body = r"Pay to `acct\_01` or `C:\~archive`, name: a\_b \~c"
    groups: t.Any = [{"notifications": [{"body": body}]}]

    plain = _unescape_groups(groups)[0]["notifications"][0]["body"]
    html_body = _drop_tilde_escape(groups)[0]["notifications"][0]["body"]

    assert plain == r"Pay to `acct\_01` or `C:\~archive`, name: a_b ~c"
    assert html_body == r"Pay to `acct\_01` or `C:\~archive`, name: a\_b ~c"


def test_code_span_detection_ignores_a_lone_backtick_run_and_stops_at_blank_lines() -> None:
    """A run with no closing run of the same length is literal, and a span never crosses a paragraph."""
    from notifications.utils import drop_gfm_tilde_escape

    assert drop_gfm_tilde_escape(r"``a` \~x") == r"``a` ~x"
    assert drop_gfm_tilde_escape("a ` \\~x\n\nb \\~y `") == "a ` ~x\n\nb ~y `"
    assert drop_gfm_tilde_escape(r"keep `a\~b` but \~c") == r"keep `a\~b` but ~c"
