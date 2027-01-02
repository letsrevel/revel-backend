"""OpenTelemetry distributed tracing setup."""

import re
import sys
import typing as t
from urllib.parse import unquote_plus

import structlog
from django.conf import settings
from django.http import HttpRequest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.sdk.resources import DEPLOYMENT_ENVIRONMENT, SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import Span, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBasedTraceIdRatio
from opentelemetry.trace import Status, StatusCode
from opentelemetry.util import types

from common.exception_logging import error_summary, traceback_without_text

logger = structlog.get_logger(__name__)

# Query params whose values must never reach Tempo (#1042): credentials (email-link tokens, signed-URL
# signatures, org/event access tokens, OAuth/OIDC callback code+state, the OIDC return URL) and text that a
# person typed (``search``, ``email``, and the Django admin ``q``, ``term`` and ``_changelist_filters``, which
# carries the changelist search to the object pages).
REDACTED_QUERY_PARAMS = frozenset(
    {"token", "sig", "ot", "et", "code", "state", "access_token", "referral_invite", "return_url"}
    | {"search", "email", "q", "term", "_changelist_filters"}
)
# Path segments that carry credentials: org/event invitation tokens (``/claim-invitation/{token}``;
# the token *id* is that same secret, so ``/tokens/{token_id}`` too), register invitations
# (``/member-register-invites/{token}``), referral invitations (``/referral/invitations/{id}``),
# a guest's reservation handle (only on the route without a login) and the integrations webhook secret
# (``/{provider}/webhook/{secret}``, where the path *is* the authentication).
_SECRET_PATH_SEGMENT = re.compile(
    r"(?:(?<=/claim-invitation/)|(?<=/webhook/)|(?<=/tokens/)|(?<=/member-register-invites/)"
    r"|(?<=/referral/invitations/))[^/?#]+"
    r"|(?<=/reservations/)[^/?#]+(?=/checkout-session/public)"
)
# Span attributes (old and new HTTP semconv) that can hold request URL data; ``url.path`` is set
# under OTEL_SEMCONV_STABILITY_OPT_IN=http / http/dup and carries path secrets.
_URL_ATTRIBUTES = ("http.target", "http.url", "url.full", "url.query", "url.path")


def redact_url_value(value: str, *, bare_query: bool = False) -> str:
    """Replace the masked query-param values and secret path segments with REDACTED.

    Args:
        value: A full URL, a path with query string, or (``bare_query``) just the query string.
        bare_query: ``value`` is a query string without the leading "?" (the ``url.query``
            attribute), so a literal "?" inside it must not be treated as the separator.

    Returns:
        ``value`` with the values of ``REDACTED_QUERY_PARAMS`` and the segments matched by
        ``_SECRET_PATH_SEGMENT`` replaced by ``REDACTED``.
    """
    if bare_query:
        base, sep, query = "", "", value
    else:
        value = _SECRET_PATH_SEGMENT.sub("REDACTED", value)
        base, sep, query = value.partition("?")
        if not sep:  # no query at all, or a bare query string passed without the flag
            base, query = "", value
    pairs = []
    for pair in query.split("&"):
        name, has_value, _ = pair.partition("=")
        if has_value and unquote_plus(name) in REDACTED_QUERY_PARAMS:
            pair = f"{name}=REDACTED"
        pairs.append(pair)
    return f"{base}{sep}{'&'.join(pairs)}"


def redact_request_span(span: trace.Span, request: HttpRequest) -> None:
    """DjangoInstrumentor request_hook: scrub credentials from the server span's URL attributes."""
    attributes = getattr(span, "attributes", None) or {}
    for key in _URL_ATTRIBUTES:
        value = attributes.get(key)
        if not isinstance(value, str):
            continue
        redacted = redact_url_value(value, bare_query=key == "url.query")
        if redacted != value:
            span.set_attribute(key, redacted)


#: Marks a wrapper, so that a second call of ``redact_span_exception_text`` does not wrap it again.
_WRAPPED = "_revel_without_exception_text"


def _safe_summary(exc: BaseException) -> str:
    """Return ``error_summary(exc)``, or only the type name if that fails."""
    try:
        return error_summary(exc)
    except Exception:  # a span step must never raise
        return type(exc).__name__


def _record_exception(
    span: Span,
    exception: BaseException,
    attributes: types.Attributes = None,
    timestamp: int | None = None,
    escaped: bool = False,
) -> None:
    """Replacement for ``Span.record_exception``: type, error codes and frames, without the text.

    Of the caller's ``attributes``, only numbers and booleans are kept, because a string can quote a value.
    """
    summary = _safe_summary(exception)
    try:
        stacktrace = traceback_without_text(exception)
    except Exception:  # a span step must never raise
        summary = stacktrace = type(exception).__name__
    kind = type(exception)
    name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
    extra = {key: value for key, value in (attributes or {}).items() if isinstance(value, (bool, int, float))}
    # ``set_status`` uses this summary when no exception is being handled at that time.
    span._revel_error_summary = summary  # type: ignore[attr-defined]
    span.add_event(
        name="exception",
        attributes={
            **extra,
            "exception.type": name,
            "exception.message": summary,
            "exception.stacktrace": stacktrace,
            "exception.escaped": str(escaped),
        },
        timestamp=timestamp,
    )


def _without_text(set_status: t.Callable[..., None]) -> t.Callable[..., None]:
    """Wrap ``Span.set_status`` so that a description holds an exception summary or nothing."""

    def wrapper(span: Span, status: Status | StatusCode, description: str | None = None) -> None:
        code = status.status_code if isinstance(status, Status) else status
        summary: str | None = None
        if code is StatusCode.ERROR:
            exc = sys.exception()
            summary = _safe_summary(exc) if exc else getattr(span, "_revel_error_summary", None)
        set_status(span, Status(code, summary))

    return wrapper


def _with_reason_type(trace_retry: t.Callable[..., None]) -> t.Callable[..., None]:
    """Wrap the Celery retry handler so that it gets the type name of the retry reason only."""

    def wrapper(*args: t.Any, **kwargs: t.Any) -> None:
        reason = kwargs.get("reason")
        if reason is not None:
            # A ``Retry`` holds the exception that caused it in ``exc``.
            kwargs["reason"] = type(getattr(reason, "exc", None) or reason).__name__
        trace_retry(*args, **kwargs)

    return wrapper


def redact_span_exception_text() -> None:
    """Keep exception text out of spans. Call it before the instrumentors connect. Safe to call again.

    A span keeps the exception type, the error codes and the stack frames.
    See ``common.exception_logging`` for the rule.
    """
    if not getattr(Span.record_exception, _WRAPPED, False):
        setattr(_record_exception, _WRAPPED, True)
        Span.record_exception = _record_exception  # type: ignore[method-assign, assignment]
    if not getattr(Span.set_status, _WRAPPED, False):
        set_status = _without_text(Span.set_status)
        setattr(set_status, _WRAPPED, True)
        Span.set_status = set_status  # type: ignore[method-assign]
    # ``celery.retry.reason`` is a plain attribute, so the span methods above do not see it.
    if getattr(CeleryInstrumentor._trace_retry, _WRAPPED, False) is not True:
        trace_retry = _with_reason_type(CeleryInstrumentor._trace_retry)
        setattr(trace_retry, _WRAPPED, True)
        CeleryInstrumentor._trace_retry = staticmethod(trace_retry)  # type: ignore[method-assign]


def init_tracing() -> None:
    """Initialize OpenTelemetry distributed tracing.

    Sets up:
    - TracerProvider with resource attributes
    - OTLP exporter to Tempo
    - Sampling based on environment
    - Auto-instrumentation for Django, Celery, PostgreSQL, Redis
    """
    if not settings.FEATURE_OBSERVABILITY:
        logger.info("Observability disabled - skipping OpenTelemetry tracing initialization")
        return

    redact_span_exception_text()

    # Create resource with service metadata
    resource = Resource.create(
        {
            SERVICE_NAME: settings.SERVICE_NAME,
            SERVICE_VERSION: settings.SERVICE_VERSION,
            DEPLOYMENT_ENVIRONMENT: settings.DEPLOYMENT_ENVIRONMENT,
        }
    )

    # Create tracer provider with sampling
    sampler = ParentBasedTraceIdRatio(settings.TRACING_SAMPLE_RATE)
    tracer_provider = TracerProvider(
        resource=resource,
        sampler=sampler,
    )

    # Configure OTLP exporter to Tempo
    otlp_exporter = OTLPSpanExporter(
        endpoint=f"{settings.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces",
    )

    # Add batch span processor (exports spans asynchronously)
    span_processor = BatchSpanProcessor(otlp_exporter)
    tracer_provider.add_span_processor(span_processor)

    # Set as global tracer provider
    trace.set_tracer_provider(tracer_provider)

    # Auto-instrument frameworks
    try:
        DjangoInstrumentor().instrument(request_hook=redact_request_span)
        CeleryInstrumentor().instrument()  # type: ignore[no-untyped-call]
        PsycopgInstrumentor().instrument()
        RedisInstrumentor().instrument()
        logger.info(
            f"OpenTelemetry tracing initialized: service={settings.SERVICE_NAME}, "
            f"sample_rate={settings.TRACING_SAMPLE_RATE}, endpoint={settings.OTEL_EXPORTER_OTLP_ENDPOINT}"
        )
    except Exception as e:
        logger.error(f"Failed to initialize OpenTelemetry tracing: {e}", exc_info=True)
