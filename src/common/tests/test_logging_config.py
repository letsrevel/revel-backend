"""Regression tests for the production logging configuration.

These lock in two related observability guarantees that are easy to break with a
one-line settings edit:

1. **#480 — every 500 keeps its traceback.** Django logs unhandled exceptions in
   admin / non-API views to the stdlib ``django.request`` logger with ``exc_info``.
   Our ``json`` formatter (a structlog ``ProcessorFormatter`` with ``format_exc_info``
   in its ``foreign_pre_chain``) must serialize that traceback into the JSON line so it
   reaches Loki. Without an error tracker (Sentry/GlitchTip — deliberately not added;
   Loki + Grafana alerting is the chosen sink), this rendering is the *only* thing that
   makes production 500s debuggable.

2. **4xx log-noise reduction.** ``django.request`` is configured at ``ERROR`` (not
   ``WARNING``) so it no longer duplicates our structured ``request_finished`` middleware
   log for every 4xx. Django's ``log_response`` emits 5xx at ERROR (kept) and 4xx at
   WARNING (dropped); django-ninja-extra's access logger is also ``django.request``.
"""

import itertools
import json
import logging
import re
import sys
import time
import typing as t

import pytest
from django.conf import settings

from revel.settings.observability import FOREIGN_PRE_CHAIN, STRUCTLOG_PROCESSORS, scrub_pii


def _build_json_formatter() -> logging.Formatter:
    """Instantiate the real ``json`` formatter from the configured LOGGING dict.

    Uses the exact ``processor`` + ``foreign_pre_chain`` from settings rather than a
    hand-rolled copy, so the test fails if either is changed in a way that drops
    traceback rendering.
    """
    logging_config = t.cast(dict[str, t.Any], settings.LOGGING)
    spec = logging_config["formatters"]["json"]
    factory = t.cast(t.Callable[..., logging.Formatter], spec["()"])
    return factory(processor=spec["processor"], foreign_pre_chain=spec["foreign_pre_chain"])


def test_django_request_error_with_exc_info_renders_traceback() -> None:
    """A ``django.request`` ERROR carrying ``exc_info`` serializes the full traceback (#480).

    Mirrors what Django's ``log_response`` emits for an unhandled admin/non-API 500.
    """
    formatter = _build_json_formatter()

    try:
        raise ValueError("boom in admin delete")
    except ValueError:
        record = logging.LogRecord(
            name="django.request",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Internal Server Error: /admin/accounts/reveluser/",
            args=(),
            exc_info=sys.exc_info(),
        )

    rendered = formatter.format(record)
    payload = json.loads(rendered)

    # The traceback lands in the structured ``exception`` field (format_exc_info), not
    # just the human message — this is the exact guarantee #420/#484 introduced.
    assert "exception" in payload, f"no traceback field in rendered log line: {payload}"
    assert "ValueError" in payload["exception"]
    assert "boom in admin delete" in payload["exception"]
    assert payload["event"] == "Internal Server Error: /admin/accounts/reveluser/"


def test_json_line_is_single_render() -> None:
    """The formatter emits one parseable JSON object, not a double-encoded string (#484)."""
    formatter = _build_json_formatter()
    record = logging.LogRecord(
        name="django.request",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Internal Server Error: /admin/",
        args=(),
        exc_info=None,
    )

    payload = json.loads(formatter.format(record))

    # A double-render regression would make ``event`` a JSON-encoded string instead of
    # the dict we assert on here.
    assert isinstance(payload, dict)
    assert payload["event"] == "Internal Server Error: /admin/"


def test_django_request_logger_configured_at_error_level() -> None:
    """``django.request`` is ERROR so redundant 4xx WARNINGs are dropped (noise fix)."""
    logging_config = t.cast(dict[str, t.Any], settings.LOGGING)
    assert logging_config["loggers"]["django.request"]["level"] == "ERROR"


def test_django_request_4xx_warning_is_filtered_out() -> None:
    """At ERROR level a 4xx WARNING (e.g. ``Not Found:``) never reaches a handler.

    Django applied ``settings.LOGGING`` via ``dictConfig`` at startup, so the live logger's
    effective level proves WARNING records are discarded before any handler runs.
    """
    logger = logging.getLogger("django.request")
    assert logger.getEffectiveLevel() == logging.ERROR
    assert not logger.isEnabledFor(logging.WARNING)
    assert logger.isEnabledFor(logging.ERROR)


@pytest.mark.parametrize("key", ["email", "new_email", "admin_email", "user_email"])
def test_scrub_pii_masks_email_in_any_key(key: str) -> None:
    """An email-shaped value is masked whatever the key name is (#1504)."""
    result = scrub_pii(None, "info", {"event": "x", key: "jane.doe@example.com"})
    assert result[key] == "[EMAIL]"


def test_scrub_pii_masks_email_inside_text() -> None:
    result = scrub_pii(None, "info", {"event": "x", "detail": "sent to jane@example.com now"})
    assert result["detail"] == "sent to [EMAIL] now"


def test_scrub_pii_masks_nested_dict_and_sequences() -> None:
    result = scrub_pii(
        None,
        "info",
        {
            "event": "x",
            "ctx": {"email": "a@example.com", "deep": {"owner_email": "b@example.com"}},
            "recipients": ["c@example.com", "d@example.com"],
            "pair": ("e@example.com", 3),
        },
    )
    assert result["ctx"] == {"email": "[EMAIL]", "deep": {"owner_email": "[EMAIL]"}}
    assert result["recipients"] == ["[EMAIL]", "[EMAIL]"]
    assert result["pair"] == ("[EMAIL]", 3)


class _Contact(t.NamedTuple):
    address: str
    attempts: int


def test_scrub_pii_masks_namedtuple_and_keeps_its_type() -> None:
    result = scrub_pii(None, "info", {"event": "x", "contact": _Contact("jane@example.com", 2)})
    assert result["contact"] == _Contact("[EMAIL]", 2)
    assert isinstance(result["contact"], _Contact)


@pytest.mark.parametrize(
    "address",
    [
        "jane.doe+tag@x.com",
        "o'brien@x.com",
        "a%b@ex.com",
        "jane.doe@example.com",
        "Jane.Doe@Example.COM",
    ],
)
def test_scrub_pii_masks_whole_local_part(address: str) -> None:
    result = scrub_pii(None, "info", {"event": "x", "detail": f"sent to {address} now"})
    assert result["detail"] == "sent to [EMAIL] now"


@pytest.mark.parametrize("encoded", ["jane%40example.com", "Jane.Doe%40Example.COM"])
def test_scrub_pii_masks_a_url_encoded_address(encoded: str) -> None:
    result = scrub_pii(None, "info", {"event": "x", "url": f"https://app.example/tickets?search={encoded}"})
    assert result["url"] == "https://app.example/tickets?search=[EMAIL]"


def test_scrub_pii_leaves_a_telegram_handle_unchanged() -> None:
    result = scrub_pii(None, "info", {"event": "x", "detail": "contact @revel_bot"})
    assert result["detail"] == "contact @revel_bot"


@pytest.mark.parametrize(
    ("joined", "expected"),
    [
        ("a@x.com|bob@y.com", "[EMAIL]|[EMAIL]"),
        ("a@x.com\\nbob@y.com", "[EMAIL]\\[EMAIL]"),
        ("a@x.com#bob@y.com", "[EMAIL]#[EMAIL]"),
        ("a@x.com~bob@y.com~c@z.com", "[EMAIL]~[EMAIL]~[EMAIL]"),
        ("@bob@example.com", "@[EMAIL]"),
        ("contact @bob@mastodon.social", "contact @[EMAIL]"),
        ("a@b.c@bob@example.com", "[EMAIL]@[EMAIL]"),
    ],
)
def test_scrub_pii_masks_addresses_that_touch(joined: str, expected: str) -> None:
    assert scrub_pii(None, "info", {"event": "x", "detail": joined})["detail"] == expected


@pytest.mark.parametrize(
    "address",
    [
        "john&jane@x.com",
        "a!b#c@x.com",
        "a{b}c~d@x.com",
        "jane%40example%2Ecom",
        "jane%40example%2ecom",
        "jane%2540example.com",
        "jane%2540example%252Ecom",
        "jane@localhost",
        "jane@[192.168.0.1]",
        "jane@[IPv6:2001:db8::1]",
        "jane\uff20example.com",
    ],
)
def test_scrub_pii_masks_rare_and_encoded_forms(address: str) -> None:
    """Every address form of #1632 is masked as a whole."""
    result = scrub_pii(None, "info", {"event": "x", "detail": f"sent to {address} now"})
    assert result["detail"] == "sent to [EMAIL] now"


@pytest.mark.parametrize(
    ("chain", "expected"),
    [
        ("jane@bob@example.com", "[EMAIL]"),
        ("jane@localhost@ now", "[EMAIL]@ now"),
        ("jane@localhost, bob@x.com", "[EMAIL], [EMAIL]"),
        ("jane@ bob@x.com", "jane@ [EMAIL]"),
        ("jane%40@example.com", "[EMAIL]"),
        ("jane%40%40example.com", "[EMAIL]"),
        ("jane%40x.y@example.com", "[EMAIL]"),
        ("jane%40x.y@", "[EMAIL]@"),
        ("jane%40.x@example.com is taken", "[EMAIL] is taken"),
        ("/tickets/jane@x.com?next=/a", "/tickets/[EMAIL]?next=/a"),
        ("%40@example.com is taken", "[EMAIL] is taken"),
        ("%2540%40example.com", "[EMAIL]"),
        ("%40jane@example.com", "[EMAIL]"),
        ("a@x.com%40@example.com", "[EMAIL][EMAIL]"),
        ("%40revel_bot", "%40revel_bot"),
        ("%40revel_bot or jane@x.com", "%40revel_bot or [EMAIL]"),
    ],
)
def test_scrub_pii_finds_the_ends_of_an_address(chain: str, expected: str) -> None:
    assert scrub_pii(None, "info", {"event": "x", "detail": chain})["detail"] == expected


def test_scrub_pii_masks_all_that_the_previous_pattern_masked() -> None:
    """In every short mix of address parts, the first pattern of the mask finds no address that is left."""
    previous = re.compile(r"(?<![\w.+'%-])[\w.+'%-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+")
    parts = ["%40", "%2540", "@", "jane", "x.com", ".", "-", "!", "=", "/", " "]
    texts = ["".join(mix) for size in range(1, 5) for mix in itertools.product(parts, repeat=size)]
    masked = {text: scrub_pii(None, "info", {"event": "x", "detail": text})["detail"] for text in texts}
    assert {text: result for text, result in masked.items() if previous.search(result)} == {}


@pytest.mark.parametrize(
    "unit_and_tail",
    [
        ("a.", "@"),
        ("a", " @"),
        ("a@", ""),
        ("@", ""),
        ("&", "@x.com"),
        ("%40", ""),
        ("a%40.", ""),
        ("a%40%40", " "),
        ("%25", ""),
        ("25", "%"),
        ("a@[", ""),
        ("a@a%2E", ""),
        ("a@x.com~", ""),
    ],
)
def test_scrub_pii_time_grows_linearly(unit_and_tail: tuple[str, str]) -> None:
    """Compare growth, not a duration: 8 times the input takes about 8 times as long, and quadratic work takes 64."""
    unit, tail = unit_and_tail

    def best_time(repeat: int) -> float:
        text = unit * repeat + tail
        times = []
        for _ in range(5):
            start = time.perf_counter()
            scrub_pii(None, "info", {"event": "x", "detail": text})
            times.append(time.perf_counter() - start)
        return min(times)

    assert best_time(64_000) < 30 * best_time(8_000)


def test_scrub_pii_leaves_text_without_at_sign_unchanged() -> None:
    result = scrub_pii(None, "info", {"event": "x", "detail": "no address here.com"})
    assert result["detail"] == "no address here.com"


def test_scrub_pii_is_not_quadratic_on_long_dotted_runs() -> None:
    start = time.perf_counter()
    scrub_pii(None, "info", {"event": "x", "detail": "a." * 4096 + "@"})
    assert time.perf_counter() - start < 0.05


def test_scrub_pii_keeps_non_email_values_under_email_keys() -> None:
    result = scrub_pii(
        None, "info", {"event": "x", "email_type": "verification", "email_log_id": "abc-123", "count": 2}
    )
    assert result["email_type"] == "verification"
    assert result["email_log_id"] == "abc-123"
    assert result["count"] == 2


def test_scrub_pii_still_redacts_sensitive_keys() -> None:
    result = scrub_pii(None, "info", {"event": "x", "password": "hunter2", "ctx": {"api_key": "k"}})
    assert result["password"] == "[REDACTED]"
    assert result["ctx"] == {"api_key": "[REDACTED]"}


def test_scrub_pii_runs_after_format_exc_info_in_both_chains() -> None:
    """The exception text is rendered first, so scrub_pii sees (and masks) it."""
    for chain in (STRUCTLOG_PROCESSORS, FOREIGN_PRE_CHAIN):
        names = [getattr(p, "__name__", type(p).__name__) for p in chain]
        assert names.index("ExceptionRenderer") < names.index("scrub_pii")


def test_exception_text_with_email_is_masked_in_rendered_line() -> None:
    """An address inside an exception message does not reach the JSON line (#1504)."""
    formatter = _build_json_formatter()
    try:
        raise ValueError("cannot send to jane.doe@example.com")
    except ValueError:
        record = logging.LogRecord(
            name="app",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    payload = json.loads(formatter.format(record))
    assert "[EMAIL]" in payload["exception"]
    assert "jane.doe@example.com" not in payload["exception"]


def test_event_message_with_email_is_masked_in_rendered_line() -> None:
    """An address in the event message string itself (an f-string log) is masked."""
    formatter = _build_json_formatter()
    record = logging.LogRecord(
        name="app",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="sent to jane.doe@example.com",
        args=(),
        exc_info=None,
    )
    payload = json.loads(formatter.format(record))
    assert payload["event"] == "sent to [EMAIL]"
