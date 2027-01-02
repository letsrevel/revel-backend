"""Credential-bearing query params never reach exported OpenTelemetry spans (#1042)."""

import typing as t
from unittest import mock

import pytest
from django.test import Client, override_settings
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from common.observability import tracing
from common.tests.instrumentation import instrumented


@pytest.fixture
def span_exporter() -> t.Iterator[InMemorySpanExporter]:
    """Instrument Django exactly as ``init_tracing`` does, exporting to memory."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with instrumented(DjangoInstrumentor(), provider, request_hook=tracing.redact_request_span):
        yield exporter


def _exported_values(exporter: InMemorySpanExporter) -> list[str]:
    spans = exporter.get_finished_spans()
    assert spans, "the instrumented request produced no span"
    return [str(value) for span in spans for value in (span.attributes or {}).values()]


@pytest.mark.django_db
@pytest.mark.parametrize("param", sorted(tracing.REDACTED_QUERY_PARAMS))
def test_credential_query_param_is_redacted_from_exported_spans(
    span_exporter: InMemorySpanExporter, param: str
) -> None:
    # REQUEST_URI mimics gunicorn, which is what makes the WSGI instrumentation record the raw
    # target (query string included) as ``http.target`` in production.
    Client().get(
        f"/api/nope?{param}=s3cr3t-value&x=1",
        REQUEST_URI=f"/api/nope?{param}=s3cr3t-value&x=1",
    )

    values = _exported_values(span_exporter)
    assert not any("s3cr3t-value" in value for value in values)
    assert f"/api/nope?{param}=REDACTED&x=1" in values


@pytest.mark.django_db
def test_non_credential_query_is_left_untouched(span_exporter: InMemorySpanExporter) -> None:
    Client().get("/api/nope?page=2&x=1", REQUEST_URI="/api/nope?page=2&x=1")

    assert "/api/nope?page=2&x=1" in _exported_values(span_exporter)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/p?token=abc&x=1", "/p?token=REDACTED&x=1"),
        ("https://h/p?x=1&sig=abc&exp=9", "https://h/p?x=1&sig=REDACTED&exp=9"),
        ("token=abc&x=1", "token=REDACTED&x=1"),  # url.query carries the bare query string
        ("/p?code=a&state=b", "/p?code=REDACTED&state=REDACTED"),
        ("/p?access_token=a&x=1", "/p?access_token=REDACTED&x=1"),
        ("/p?x=1", "/p?x=1"),
        ("/api/events/?search=Jane+Doe&page=2", "/api/events/?search=REDACTED&page=2"),
        (
            "/api/organization-admin/o/user-lookup?email=a%40b.com",
            "/api/organization-admin/o/user-lookup?email=REDACTED",
        ),
        ("/admin/events/event/?q=Jane&o=1", "/admin/events/event/?q=REDACTED&o=1"),
        (
            "/admin/events/event/1/change/?_changelist_filters=q%3DJane%2BDoe",
            "/admin/events/event/1/change/?_changelist_filters=REDACTED",
        ),
        ("/admin/autocomplete/?term=Jane&app_label=events", "/admin/autocomplete/?term=REDACTED&app_label=events"),
        (
            "/api/auth/oidc/google/start?return_url=%2Fx%3Ftoken%3Dabc&return_host=h",
            "/api/auth/oidc/google/start?return_url=REDACTED&return_host=h",
        ),
        ("/p", "/p"),
        ("/p?to%6Ben=abc", "/p?to%6Ben=REDACTED"),  # percent-encoded name
        ("/p?token", "/p?token"),  # no value, nothing to leak
        # Secrets carried in the path: invitation tokens and the integrations webhook secret.
        ("/api/events/claim-invitation/abc123", "/api/events/claim-invitation/REDACTED"),
        ("/api/organizations/claim-invitation/abc?x=1", "/api/organizations/claim-invitation/REDACTED?x=1"),
        ("https://h/api/integrations/eventbrite/webhook/s3", "https://h/api/integrations/eventbrite/webhook/REDACTED"),
        (
            "/api/integrations/eventbrite/webhook/s3?token=t",
            "/api/integrations/eventbrite/webhook/REDACTED?token=REDACTED",
        ),
        ("/api/events/claim-invitation/", "/api/events/claim-invitation/"),  # nothing after the prefix
        # A token id is the secret of its invitation link: preview and admin routes carry it.
        ("/api/events/tokens/abc", "/api/events/tokens/REDACTED"),
        ("/api/organizations/tokens/abc", "/api/organizations/tokens/REDACTED"),
        ("/api/organization-admin/org/tokens/abc", "/api/organization-admin/org/tokens/REDACTED"),
        ("/api/organization-admin/org/tokens", "/api/organization-admin/org/tokens"),
        ("/api/member-register-invites/abc", "/api/member-register-invites/REDACTED"),
        ("/api/member-register-invites/abc/claim", "/api/member-register-invites/REDACTED/claim"),
        ("/api/referral/invitations/abc", "/api/referral/invitations/REDACTED"),
        ("/register?referral_invite=abc&x=1", "/register?referral_invite=REDACTED&x=1"),
        # The guest route has no login: the reservation id is the credential there, and only there.
        (
            "/api/events/reservations/abc/checkout-session/public",
            "/api/events/reservations/REDACTED/checkout-session/public",
        ),
        ("/api/events/reservations/abc/checkout-session", "/api/events/reservations/abc/checkout-session"),
    ],
)
def test_redact_url_value(value: str, expected: str) -> None:
    assert tracing.redact_url_value(value) == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "target",
    ["/api/events/claim-invitation/s3cr3t-value", "/api/integrations/eventbrite/webhook/s3cr3t-value"],
)
def test_path_secret_is_redacted_from_exported_spans(span_exporter: InMemorySpanExporter, target: str) -> None:
    """Invitation tokens and webhook secrets travel in the path, not the query string."""
    Client().post(target, REQUEST_URI=target)

    values = _exported_values(span_exporter)
    assert not any("s3cr3t-value" in value for value in values)
    assert target.replace("s3cr3t-value", "REDACTED") in values


@override_settings(FEATURE_OBSERVABILITY=True)
def test_init_tracing_wires_the_redaction_hook() -> None:
    with (
        mock.patch.object(tracing, "redact_span_exception_text"),
        mock.patch.object(tracing, "DjangoInstrumentor") as django_instrumentor,
        mock.patch.object(tracing, "CeleryInstrumentor"),
        mock.patch.object(tracing, "PsycopgInstrumentor"),
        mock.patch.object(tracing, "RedisInstrumentor"),
        mock.patch.object(tracing, "OTLPSpanExporter"),
        mock.patch("common.observability.tracing.trace.set_tracer_provider"),
    ):
        tracing.init_tracing()

    django_instrumentor.return_value.instrument.assert_called_once_with(request_hook=tracing.redact_request_span)


def test_bare_query_with_literal_question_mark_still_redacts() -> None:
    """``url.query`` has no leading "?": a literal "?" later in it must not hide the token (CodeRabbit)."""
    assert tracing.redact_url_value("token=secret&next=?", bare_query=True) == "token=REDACTED&next=?"


def test_hook_treats_url_query_as_bare() -> None:
    class _Span:
        def __init__(self) -> None:
            self.attributes: dict[str, str] = {"url.query": "token=secret&next=?", "http.target": "/p?next=?&token=s"}

        def set_attribute(self, key: str, value: str) -> None:
            self.attributes[key] = value

    span = _Span()
    tracing.redact_request_span(span, None)  # type: ignore[arg-type]
    assert span.attributes["url.query"] == "token=REDACTED&next=?"
    assert "token=REDACTED" in span.attributes["http.target"]


def test_hook_redacts_path_secret_in_url_path() -> None:
    """Under OTEL_SEMCONV_STABILITY_OPT_IN=http(/dup) the path is in ``url.path`` (CodeRabbit)."""

    class _Span:
        def __init__(self) -> None:
            self.attributes: dict[str, str] = {
                "url.path": "/api/events/claim-invitation/s3cr3t",
                "http.target": "/api/integrations/eventbrite/webhook/s3cr3t",
            }

        def set_attribute(self, key: str, value: str) -> None:
            self.attributes[key] = value

    span = _Span()
    tracing.redact_request_span(span, None)  # type: ignore[arg-type]
    assert span.attributes["url.path"] == "/api/events/claim-invitation/REDACTED"
    assert span.attributes["http.target"] == "/api/integrations/eventbrite/webhook/REDACTED"
