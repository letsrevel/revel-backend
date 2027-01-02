"""The rendered log lines of Django and Celery failures: type and stack frames, no exception text."""

import contextlib
import io
import json
import logging
import typing as t
import warnings

import pytest
from celery.app.trace import report_internal_error
from celery.exceptions import Reject, Retry
from django.contrib import admin
from django.core.exceptions import SuspiciousOperation
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.test import override_settings
from django.test.client import Client
from django.urls import path, reverse

from accounts.models import RevelUser
from common.observability import log_redaction
from revel.celery import app

TYPED = "TYPEDSENTINEL"


def _boom_view(request: HttpRequest, token: str) -> HttpResponse:
    raise ValueError(f"cannot use {TYPED}")


def _suspicious_view(request: HttpRequest) -> HttpResponse:
    raise SuspiciousOperation(f"cannot use {TYPED}")


def _host_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse(request.get_host())


urlpatterns = [
    path("claim-invitation/<str:token>", _boom_view),
    path("suspicious", _suspicious_view),
    path("host", _host_view),
]


def _lines(stream: io.StringIO, logger_event: str) -> list[dict[str, t.Any]]:
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    return [line for line in lines if logger_event in line["event"]]


def _assert_traceback(line: dict[str, t.Any], function: str) -> None:
    assert line["level"] == "error"
    assert line["error"] == "ValueError"
    assert f"in {function}" in line["exception"]
    assert line["exception"].endswith("ValueError")


@pytest.mark.django_db
@pytest.mark.urls(__name__)
def test_a_view_error_line(client: Client, rendered_log: io.StringIO) -> None:
    client.raise_request_exception = False

    assert client.get(f"/claim-invitation/{TYPED}").status_code == 500

    [line] = _lines(rendered_log, "Internal Server Error")
    assert line["event"] == "Internal Server Error: /claim-invitation/REDACTED"
    _assert_traceback(line, "_boom_view")
    assert TYPED not in rendered_log.getvalue()


@pytest.mark.django_db
def test_an_admin_error_line(admin_client: Client, monkeypatch: pytest.MonkeyPatch, rendered_log: io.StringIO) -> None:
    def failing_queryset(request: HttpRequest) -> t.Any:
        raise ValueError(f"cannot use {TYPED}")

    monkeypatch.setattr(admin.site._registry[RevelUser], "get_queryset", failing_queryset)
    admin_client.raise_request_exception = False
    url = reverse("admin:accounts_reveluser_changelist")

    assert admin_client.get(url).status_code == 500

    [line] = _lines(rendered_log, "Internal Server Error")
    assert line["event"] == f"Internal Server Error: {url}"
    _assert_traceback(line, "failing_queryset")
    assert TYPED not in rendered_log.getvalue()


@app.task(name="common.tests.log_redaction_failing", throws=(KeyError,))
def _failing_task(error: str) -> None:
    if error == "retry":
        raise Retry(exc=ValueError(TYPED), when=t.cast(t.Any, 5))
    if error == "expected":
        raise KeyError(TYPED)
    raise ValueError(TYPED)


@pytest.mark.parametrize(
    ("error", "level", "outcome"),
    [
        ("unexpected", "error", "raised unexpected: ValueError"),
        ("expected", "info", "raised expected: KeyError"),
        ("retry", "info", "retry: Retry in 5s: ValueError"),
    ],
)
def test_a_celery_outcome_line(error: str, level: str, outcome: str, rendered_log: io.StringIO) -> None:
    result = _failing_task.apply(args=(error,), throw=False)

    [line] = _lines(rendered_log, result.id)
    assert line["event"] == f"Task common.tests.log_redaction_failing[{result.id}] {outcome}"
    assert line["level"] == level
    assert TYPED not in rendered_log.getvalue()
    if error == "unexpected":
        _assert_traceback(line, "_failing_task")


@pytest.mark.parametrize(
    ("message", "args"),
    [
        ("Task %s[%s] on_success handler raised: %r", ("name", "id")),
        ("Process cleanup failed: %r", ()),
    ],
)
def test_a_celery_handler_error_line(message: str, args: tuple[str, ...], rendered_log: io.StringIO) -> None:
    """The other log calls of ``celery.app.trace`` that hold an exception."""
    try:
        raise ValueError(TYPED)
    except ValueError as exc:
        logging.getLogger("celery.app.trace").exception(message, *args, exc)

    [line] = _lines(rendered_log, message.split("%")[0])
    assert line["event"] == message % (*args, "ValueError")
    assert line["error"] == "ValueError"
    assert TYPED not in rendered_log.getvalue()


@pytest.mark.parametrize("name", ["django.request", "celery.app.trace"])
def test_a_line_that_cannot_be_redacted(name: str, monkeypatch: pytest.MonkeyPatch, rendered_log: io.StringIO) -> None:
    def broken(exc: BaseException) -> str:
        raise RuntimeError("broken")

    monkeypatch.setattr(log_redaction, "error_summary", broken)
    try:
        raise ValueError(TYPED)
    except ValueError as exc:
        logging.getLogger(name).error("failed: %s", exc, exc_info=True)

    [line] = _lines(rendered_log, log_redaction.FAILED_EVENT)
    assert line["level"] == "error"
    assert line["logger"] == name
    assert "exception" not in line
    assert TYPED not in rendered_log.getvalue()


def test_another_logger_keeps_its_message(rendered_log: io.StringIO) -> None:
    logging.getLogger("common.other").warning("saw %s", "this value")

    [line] = _lines(rendered_log, "saw")
    assert line["event"] == "saw this value"
    assert "positional_args" not in line


@contextlib.contextmanager
def _logged_warnings() -> t.Iterator[None]:
    """Send warnings to the console handler, as a worker does."""
    handlers = logging.getLogger("django.request").handlers
    logger = logging.getLogger("py.warnings")
    logger.handlers, logger.propagate = handlers, False
    logging.captureWarnings(True)
    try:
        yield
    finally:
        logging.captureWarnings(False)
        logger.handlers, logger.propagate = [], True


@pytest.mark.filterwarnings("default::RuntimeWarning")
def test_a_celery_internal_error_warning_line(rendered_log: io.StringIO) -> None:
    """``report_internal_error`` warns with the exception in the message, and a worker logs warnings."""
    with _logged_warnings():
        try:
            raise ValueError(f"cannot use {TYPED}")
        except ValueError as exc:
            report_internal_error(_failing_task, exc)

    [line] = _lines(rendered_log, "outside body")
    assert line["event"] == "Exception raised outside body"
    assert line["error"] == "ValueError"
    assert "test_a_celery_internal_error_warning_line" in line["exception"]
    assert TYPED not in rendered_log.getvalue()


@pytest.mark.filterwarnings("default::UserWarning")
def test_an_ordinary_warning_keeps_its_message(rendered_log: io.StringIO) -> None:
    with _logged_warnings():
        warnings.warn("the cache is almost full", UserWarning, stacklevel=1)

    [line] = _lines(rendered_log, "the cache is almost full")
    assert "UserWarning" in line["event"]


@app.task(name="common.tests.log_redaction_rejecting")
def _rejecting_task() -> None:
    raise Reject(reason=TYPED)


def test_a_celery_reject_line(rendered_log: io.StringIO) -> None:
    result = _rejecting_task.apply(throw=False)

    [line] = _lines(rendered_log, result.id)
    assert line["event"] == f"Task common.tests.log_redaction_rejecting[{result.id}] Reject"
    assert TYPED not in rendered_log.getvalue()


class _UnpicklableError(Exception):
    """``pickle`` cannot build it again: ``args`` does not hold both parameters."""

    def __init__(self, first: str, second: str) -> None:
        super().__init__(first)


@app.task(name="common.tests.log_redaction_unpicklable")
def _unpicklable_task() -> None:
    raise _UnpicklableError(TYPED, TYPED)


def test_a_celery_line_names_the_original_exception_type(rendered_log: io.StringIO) -> None:
    result = _unpicklable_task.apply(throw=False)

    [line] = _lines(rendered_log, result.id)
    assert line["error"] == "_UnpicklableError"
    assert line["event"].endswith("raised unexpected: _UnpicklableError")
    assert TYPED not in rendered_log.getvalue()


@pytest.mark.django_db(transaction=True)
def test_a_failed_robust_on_commit_line(rendered_log: io.StringIO) -> None:
    """``transaction=True``: Django itself must run the callback and write the line."""

    def send_the_receipt() -> None:
        raise ValueError(f"cannot use {TYPED}")

    with transaction.atomic():
        transaction.on_commit(send_the_receipt, robust=True)

    [line] = _lines(rendered_log, "in on_commit()")
    assert line["event"].endswith("send_the_receipt in on_commit() during transaction (ValueError).")
    _assert_traceback(line, "send_the_receipt")
    assert TYPED not in rendered_log.getvalue()


@pytest.mark.django_db
@pytest.mark.urls(__name__)
@override_settings(ALLOWED_HOSTS=["testserver"])
@pytest.mark.parametrize(
    ("url", "host", "error"),
    [
        ("/suspicious", "testserver", "SuspiciousOperation"),
        ("/host", f"{TYPED}.example", "DisallowedHost"),
    ],
)
def test_a_suspicious_operation_line(
    client: Client, url: str, host: str, error: str, rendered_log: io.StringIO
) -> None:
    response = client.get(url, headers={"host": host})

    assert response.status_code == 400
    [line] = [line for line in _lines(rendered_log, error) if line.get("error") == error]
    assert line["event"] == error
    assert TYPED.lower() not in rendered_log.getvalue().lower()


def test_a_security_line_without_an_exception_keeps_its_message(rendered_log: io.StringIO) -> None:
    logging.getLogger("django.security.csrf").warning("Forbidden (%s): %s", "CSRF cookie not set.", "/path")

    [line] = _lines(rendered_log, "Forbidden")
    assert line["event"] == "Forbidden (CSRF cookie not set.): /path"
