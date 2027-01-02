"""The request log context and the error log of a non-API view: no path credential, no exception text."""

import typing as t

import pytest
import structlog
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory
from structlog.testing import capture_logs

from common.middleware.observability import StructlogContextMiddleware

_PATH = "/api/events/tokens/s3cret"
_REDACTED = "/api/events/tokens/REDACTED"


def test_the_bound_path_holds_no_credential(rf: RequestFactory, settings: t.Any) -> None:
    settings.FEATURE_OBSERVABILITY = True
    bound: list[str] = []

    def view(request: HttpRequest) -> HttpResponse:
        bound.append(structlog.contextvars.get_contextvars()["path"])
        return HttpResponse()

    StructlogContextMiddleware(view)(rf.get(_PATH))

    assert bound == [_REDACTED]


def test_the_error_log_holds_no_path_credential(rf: RequestFactory, settings: t.Any) -> None:
    settings.FEATURE_OBSERVABILITY = True

    def view(request: HttpRequest) -> HttpResponse:
        raise RuntimeError("boom")

    with capture_logs() as logs, pytest.raises(RuntimeError):
        StructlogContextMiddleware(view)(rf.get(_PATH))

    assert [log["path"] for log in logs] == [_REDACTED]


def test_the_error_log_of_a_view_holds_no_exception_text(rf: RequestFactory, settings: t.Any) -> None:
    settings.FEATURE_OBSERVABILITY = True
    error = RuntimeError("TYPEDVALUE")

    def view(request: HttpRequest) -> HttpResponse:
        raise error

    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        StructlogContextMiddleware(view)(rf.get("/admin/thing/"))

    assert raised.value is error
    [log] = logs
    assert log["event"] == "unhandled_exception"
    assert "TYPEDVALUE" not in str(log)
    assert log["error"] == "RuntimeError"
    assert "test_observability_middleware.py" in log["exception"]
