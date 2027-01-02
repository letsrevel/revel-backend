"""Exported OpenTelemetry spans describe an exception without its text."""

import contextlib
import typing as t
from unittest import mock

import psycopg
import pytest
from celery import Task, shared_task
from django.db import connection
from django.http import HttpRequest, HttpResponse
from django.test import Client, override_settings
from django.urls import path
from opentelemetry import trace
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor  # type: ignore[attr-defined]
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, Span, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode

from common.observability import tracing

SENTINEL = "typed-by-a-person"


@pytest.fixture
def restore_sdk() -> t.Iterator[None]:
    """Put the SDK and instrumentation classes back after a test patches them."""
    originals = [
        (Span, "record_exception", Span.__dict__["record_exception"]),
        (Span, "set_status", Span.__dict__["set_status"]),
        (CeleryInstrumentor, "_trace_retry", CeleryInstrumentor.__dict__["_trace_retry"]),
    ]
    try:
        yield
    finally:
        for owner, name, value in originals:
            setattr(owner, name, value)


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def provider(restore_sdk: None, exporter: InMemorySpanExporter) -> TracerProvider:
    """A tracer provider with the redaction in place, exporting to memory."""
    tracing.redact_span_exception_text()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider


@contextlib.contextmanager
def _instrumented(instrumentor: BaseInstrumentor, provider: TracerProvider, **kwargs: t.Any) -> t.Iterator[None]:
    """Instrument with ``provider``. Then put back the instrumentation that the app startup made, if any."""
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    if was_instrumented:
        instrumentor.uninstrument()
    instrumentor.instrument(tracer_provider=provider, **kwargs)
    try:
        yield
    finally:
        instrumentor.uninstrument()
        if was_instrumented:
            instrumentor.instrument(**kwargs)


def _dump(span: ReadableSpan) -> str:
    """Return all the text that an exporter gets from ``span``."""
    return repr(
        [
            span.name,
            span.status.description,
            dict(span.attributes or {}),
            [(event.name, dict(event.attributes or {})) for event in span.events],
        ]
    )


def _exception_event(span: ReadableSpan) -> dict[str, t.Any]:
    (event, *_) = [event for event in span.events if event.name == "exception"]
    return dict(event.attributes or {})


def _assert_described(span: ReadableSpan, type_name: str, frame: str) -> None:
    """The span is an error that names the type and the frames, and holds no exception text."""
    assert SENTINEL not in _dump(span)
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description
    assert span.status.description.startswith(type_name)
    event = _exception_event(span)
    assert type_name in event["exception.type"]
    assert type_name in event["exception.message"]
    assert frame in event["exception.stacktrace"]


def _raise_typed_value() -> None:
    raise ValueError(f"bad input: {SENTINEL}")


@pytest.mark.parametrize("how", ["start_as_current_span", "start_span"])
def test_span_context_managers_record_no_text(
    provider: TracerProvider, exporter: InMemorySpanExporter, how: str
) -> None:
    with pytest.raises(ValueError), getattr(provider.get_tracer(__name__), how)("work"):
        _raise_typed_value()

    (span,) = exporter.get_finished_spans()
    _assert_described(span, "ValueError", "_raise_typed_value")


def test_caller_attributes_and_descriptions_carry_no_text(
    provider: TracerProvider, exporter: InMemorySpanExporter
) -> None:
    with provider.get_tracer(__name__).start_as_current_span("work") as span:
        span.record_exception(
            ValueError(SENTINEL),
            attributes={"exception.message": SENTINEL, "detail": SENTINEL, "attempt": 2},
        )
        span.set_status(Status(StatusCode.ERROR, SENTINEL))
        span.set_status(StatusCode.ERROR, SENTINEL)

    (finished,) = exporter.get_finished_spans()
    assert SENTINEL not in _dump(finished)
    assert _exception_event(finished)["attempt"] == 2
    assert finished.status.description == "ValueError"


def test_failed_database_query_records_codes_and_no_text(
    provider: TracerProvider, exporter: InMemorySpanExporter, django_db_blocker: t.Any, django_db_setup: None
) -> None:
    """A real failed query on a new psycopg connection, through the psycopg instrumentation."""
    db = connection.settings_dict
    with django_db_blocker.unblock(), _instrumented(PsycopgInstrumentor(), provider):
        with psycopg.connect(
            dbname=db["NAME"], user=db["USER"], password=db["PASSWORD"], host=db["HOST"], port=db["PORT"]
        ) as conn:
            with pytest.raises(psycopg.errors.InvalidTextRepresentation) as error:
                conn.cursor().execute("SELECT CAST(%s::text AS integer)", [SENTINEL])

    assert SENTINEL in str(error.value)
    (span,) = exporter.get_finished_spans()
    _assert_described(span, "InvalidTextRepresentation", "dbapi")
    assert span.status.description == "InvalidTextRepresentation sqlstate=22P02"


def _failing_view(request: HttpRequest) -> HttpResponse:
    _raise_typed_value()
    return HttpResponse()


urlpatterns = [path("boom", _failing_view)]


@pytest.mark.django_db
@override_settings(ROOT_URLCONF=__name__)
def test_view_server_error_records_no_text(provider: TracerProvider, exporter: InMemorySpanExporter) -> None:
    with _instrumented(DjangoInstrumentor(), provider, request_hook=tracing.redact_request_span):
        response = Client(raise_request_exception=False).get("/boom")

    assert response.status_code == 500
    (span,) = exporter.get_finished_spans()
    _assert_described(span, "ValueError", "_raise_typed_value")


@shared_task(name="common.tests.tracing_failing")
def _failing_task() -> None:
    _raise_typed_value()


@shared_task(name="common.tests.tracing_expected", throws=(ValueError,))
def _expected_failure_task() -> None:
    _raise_typed_value()


@shared_task(name="common.tests.tracing_retrying", bind=True, max_retries=1)
def _retrying_task(self: Task) -> None:  # type: ignore[type-arg]
    if not self.request.retries:
        try:
            _raise_typed_value()
        except ValueError as exc:
            raise self.retry(exc=exc, countdown=0)


@pytest.fixture
def celery_instrumented(provider: TracerProvider) -> t.Iterator[None]:
    with _instrumented(CeleryInstrumentor(), provider):  # type: ignore[no-untyped-call]
        yield


@override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
def test_celery_failure_records_no_text(celery_instrumented: None, exporter: InMemorySpanExporter) -> None:
    _failing_task.apply(throw=False)

    (span,) = exporter.get_finished_spans()
    _assert_described(span, "ValueError", "_raise_typed_value")


@pytest.mark.parametrize("as_status", [True, False], ids=["Status", "StatusCode"])
@pytest.mark.parametrize("code", [StatusCode.OK, StatusCode.UNSET, StatusCode.ERROR], ids=lambda code: code.name)
def test_set_status_keeps_the_status_code(
    provider: TracerProvider, exporter: InMemorySpanExporter, code: StatusCode, as_status: bool
) -> None:
    with provider.get_tracer(__name__).start_as_current_span("work") as span:
        span.set_status(Status(code) if as_status else code)

    (finished,) = exporter.get_finished_spans()
    assert finished.status.status_code is code


def test_celery_retry_keeps_only_the_reason_type(celery_instrumented: None, exporter: InMemorySpanExporter) -> None:
    _retrying_task.apply(throw=False)

    spans = exporter.get_finished_spans()
    assert all(SENTINEL not in _dump(span) for span in spans)
    assert all(span.status.status_code is not StatusCode.ERROR for span in spans)
    reasons = [span.attributes["celery.retry.reason"] for span in spans if "celery.retry.reason" in span.attributes]  # type: ignore[operator, index]
    assert reasons == ["ValueError"]


def test_second_call_does_not_wrap_again(provider: TracerProvider) -> None:
    wrapped = (Span.record_exception, Span.set_status, CeleryInstrumentor._trace_retry)

    tracing.redact_span_exception_text()

    assert (Span.record_exception, Span.set_status, CeleryInstrumentor._trace_retry) == wrapped


def test_failed_redaction_records_the_type_name_only(provider: TracerProvider, exporter: InMemorySpanExporter) -> None:
    with (
        mock.patch.object(tracing, "error_summary", side_effect=RuntimeError),
        mock.patch.object(tracing, "traceback_without_text", side_effect=RuntimeError),
        pytest.raises(ValueError),
        provider.get_tracer(__name__).start_as_current_span("work"),
    ):
        _raise_typed_value()

    (span,) = exporter.get_finished_spans()
    assert SENTINEL not in _dump(span)
    assert span.status.description == "ValueError"
    assert _exception_event(span)["exception.message"] == "ValueError"
    assert _exception_event(span)["exception.stacktrace"] == "ValueError"


@pytest.mark.parametrize("enabled", [True, False])
def test_init_tracing_redacts_only_when_tracing_is_on(restore_sdk: None, enabled: bool) -> None:
    with (
        override_settings(FEATURE_OBSERVABILITY=enabled),
        mock.patch.object(tracing, "DjangoInstrumentor"),
        mock.patch.object(tracing, "CeleryInstrumentor") as celery,
        mock.patch.object(tracing, "PsycopgInstrumentor"),
        mock.patch.object(tracing, "RedisInstrumentor"),
        mock.patch.object(tracing, "OTLPSpanExporter"),
        mock.patch.object(trace, "set_tracer_provider"),
        mock.patch.object(tracing, "redact_span_exception_text") as redact,
    ):
        calls = mock.Mock()
        calls.attach_mock(redact, "redact")
        calls.attach_mock(celery, "celery")
        tracing.init_tracing()

    assert redact.called is enabled
    if enabled:
        names = [name for name, _, _ in calls.mock_calls]
        assert names.index("redact") < names.index("celery().instrument")
