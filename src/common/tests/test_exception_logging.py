"""Failure logs describe an exception without its text (#1650)."""

import smtplib
import typing as t
from unittest.mock import patch

import httpx
import pytest
import stripe
from structlog.testing import capture_logs

from common.exception_logging import error_summary, traceback_without_text
from common.tasks import _execute_email_callback, send_email
from events.exceptions import StripeRefundFailed

SECRET = "quoted-input-value"


class _Unprintable(Exception):
    @property
    def code(self) -> str:
        raise RuntimeError(SECRET)

    def __str__(self) -> str:
        raise RuntimeError(SECRET)


def _raised(exc: Exception, cause: Exception | None = None) -> Exception:
    try:
        raise exc from cause
    except Exception as caught:
        return caught


def _stripe_error() -> stripe.StripeError:
    return stripe.InvalidRequestError(
        SECRET,
        param="customer",
        code="resource_missing",
        http_status=404,
        headers={"request-id": "req_1"},
        json_body={"error": {"message": SECRET}},
    )


def test_error_summary_of_a_plain_error_is_the_type_name() -> None:
    assert error_summary(ValueError(SECRET)) == "ValueError"


def test_error_summary_keeps_the_stripe_codes() -> None:
    """On-call must still tell a declined card from a missing object."""
    assert (
        error_summary(_stripe_error())
        == "InvalidRequestError code=resource_missing param=customer status=404 request_id=req_1"
    )
    declined = stripe.CardError(SECRET, param=None, code="card_declined", http_status=402)
    assert error_summary(declined) == "CardError code=card_declined status=402"


def test_error_summary_keeps_http_and_smtp_status() -> None:
    request = httpx.Request("GET", f"https://x.test/{SECRET}")
    http_error = httpx.HTTPStatusError(SECRET, request=request, response=httpx.Response(503, request=request))
    assert error_summary(http_error) == "HTTPStatusError status=503"
    assert error_summary(smtplib.SMTPDataError(550, SECRET.encode())) == "SMTPDataError status=550"


def test_error_summary_names_the_cause() -> None:
    exc = _raised(StripeRefundFailed(SECRET), _stripe_error())
    assert error_summary(exc).startswith("StripeRefundFailed from InvalidRequestError code=resource_missing")


@pytest.mark.parametrize("value", ["two words", "a@x.com", "x" * 101, "", None, object(), {"a": 1}])
def test_error_summary_drops_an_attribute_that_is_not_an_identifier(value: t.Any) -> None:
    exc = ValueError(SECRET)
    exc.code = value  # type: ignore[attr-defined]
    assert error_summary(exc) == "ValueError"


def test_helpers_do_not_raise_for_an_unprintable_error() -> None:
    exc = _raised(_Unprintable())
    assert error_summary(exc) == "_Unprintable"
    assert traceback_without_text(exc).endswith("\n_Unprintable")


def test_helpers_stop_on_a_cause_cycle() -> None:
    first, second = ValueError(), KeyError()
    first.__cause__, second.__cause__ = second, first
    assert error_summary(first) == "ValueError from KeyError"
    assert traceback_without_text(first).count("Traceback") == 2


def test_traceback_without_text_keeps_frames_and_types_of_the_chain() -> None:
    try:
        try:
            raise KeyError(SECRET)
        except KeyError:
            raise ValueError(SECRET)
    except ValueError as exc:
        rendered = traceback_without_text(exc)
    assert SECRET not in rendered
    assert rendered.index("KeyError\n") < rendered.index("\nValueError")
    assert "test_traceback_without_text_keeps_frames_and_types_of_the_chain" in rendered


def test_traceback_without_text_respects_from_none() -> None:
    try:
        try:
            raise KeyError(SECRET)
        except KeyError:
            raise ValueError(SECRET) from None
    except ValueError as exc:
        assert "KeyError\n" not in traceback_without_text(exc)


def test_failed_email_callback_does_not_log_the_send_error() -> None:
    data = {"module": "accounts.tasks", "function": "mark_reminder_sent", "kwargs": {"token_id": "1"}}
    with patch("accounts.tasks.mark_reminder_sent", side_effect=ValueError(SECRET)), capture_logs() as logs:
        _execute_email_callback(data, success=False, error_message=SECRET)
    (entry,) = [log for log in logs if log["event"] == "email_callback_failed"]
    assert entry["error"] == "ValueError"
    assert SECRET not in str(entry)


@pytest.mark.django_db
def test_failed_reminder_email_logs_no_error_text_on_any_line() -> None:
    """The send error goes to the callback too, and the callback logs its own line."""
    data = {
        "module": "accounts.tasks",
        "function": "mark_reminder_sent",
        "kwargs": {"user_id": "1", "reminder_type": "early"},
    }
    with (
        patch("django.core.mail.EmailMultiAlternatives.send", side_effect=smtplib.SMTPException(SECRET)),
        capture_logs() as logs,
        pytest.raises(smtplib.SMTPException),
    ):
        send_email(to="a@example.com", subject="s", body="b", callback_data=data)
    assert {"email_send_failed", "reminder_email_failed"} <= {log["event"] for log in logs}
    assert SECRET not in str(logs)


def test_an_attribute_named_like_a_database_field_is_not_read() -> None:
    """Only ``diag`` gives a table, column or constraint: a plain attribute can hold anything."""
    exc = RuntimeError("boom")
    exc.table, exc.column, exc.constraint = "a", "b", "c"  # type: ignore[attr-defined]

    assert error_summary(exc) == "RuntimeError"
