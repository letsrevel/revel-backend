"""Instrument a framework for one test, also when the app startup instrumented it already."""

import contextlib
import typing as t

from opentelemetry.instrumentation.instrumentor import BaseInstrumentor  # type: ignore[attr-defined]
from opentelemetry.sdk.trace import TracerProvider


@contextlib.contextmanager
def instrumented(instrumentor: BaseInstrumentor, provider: TracerProvider, **kwargs: t.Any) -> t.Iterator[None]:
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
