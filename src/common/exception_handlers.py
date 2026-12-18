"""Shared building blocks for per-app exception handlers.

Each Django app self-registers its exception handlers on the global
``NinjaExtraAPI`` from its ``AppConfig.ready`` hook, mapping an exception type
to an HTTP status code in one place. This module holds the reusable pieces so
every app's ``exception_handlers.py`` stays a thin declarative table:

- :func:`format_validation_error` — flatten a Django ``ValidationError`` (or any
  exception) into a single-line string.
- :func:`make_simple_handler` — render ``str(exc)`` as ``{"detail": ...}`` (for
  exceptions raised *with* a meaningful message or ``ValidationError`` content).
- :func:`make_static_handler` — render a fixed, translatable message as
  ``{"detail": ...}`` (for exceptions raised bare, where ``str(exc)`` is empty).
- :func:`register_handlers` — install a ``{exc_type: handler}`` mapping on the API.

``common`` also owns one handler of its own, :func:`handle_vies_unavailable`, for the
coded VAT-ID 503s raised by the shared VIES service; it needs a ``code`` in the body, so it
can't use the generic builders, and :func:`register` installs it from ``CommonConfig.ready``
like any other app.

Ninja Extra dispatches exceptions by MRO — most specific registered handler
wins — so app-specific handlers take precedence over the generic
``ValidationError → 400`` global defined in :mod:`api.api`.

Kept deliberately lightweight (Django + ninja only, no models/Celery imports) so
it is safe to import from an ``AppConfig.ready`` hook.
"""

import typing as t

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpRequest, HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.utils.functional import Promise
from django.utils.translation import gettext as _
from ninja.responses import Response

from common.exceptions import PreconditionFailedError, VIESUnavailableResponseError

ExceptionHandler = t.Callable[[HttpRequest, Exception | t.Type[Exception]], HttpResponse]


class SupportsExceptionHandlerRegistration(t.Protocol):
    """Structural type for the subset of ``NinjaExtraAPI`` we depend on."""

    def add_exception_handler(self, exc_class: type[Exception], handler: ExceptionHandler) -> None:
        """Register ``handler`` for ``exc_class`` on the API."""
        ...


def format_validation_error(exc: DjangoValidationError | Exception) -> str:
    """Render a Django ``ValidationError`` (or arbitrary exception) into a single-line string.

    Prefers ``message_dict`` when present (``full_clean`` / ``validate_constraints``
    output), falls back to ``messages`` (string-only constructions), and finally
    to ``str(exc)``.

    Args:
        exc: A ``DjangoValidationError`` or any other ``Exception``.

    Returns:
        A flat string suitable for embedding in an HTTP error response.
    """
    if isinstance(exc, DjangoValidationError):
        if hasattr(exc, "message_dict"):
            return "; ".join(f"{field}: {', '.join(map(str, msgs))}" for field, msgs in exc.message_dict.items())
        if hasattr(exc, "messages"):
            return "; ".join(str(m) for m in exc.messages)
    return str(exc)


def make_simple_handler(status: int) -> ExceptionHandler:
    """Build a handler that renders ``exc`` as a ``{"detail": ...}`` JSON body.

    Use for exceptions raised with a meaningful message or ``ValidationError``
    content (see :func:`format_validation_error`).
    """

    def handler(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
        return Response(status=status, data={"detail": format_validation_error(t.cast(Exception, exc))})

    return handler


def make_static_handler(status: int, message: str | Promise) -> ExceptionHandler:
    """Build a handler that renders a fixed ``message`` as a ``{"detail": ...}`` JSON body.

    Use for exceptions raised bare (``raise FooError``) where ``str(exc)`` is
    empty. ``message`` may be a lazy translation proxy; it is stringified at
    request time.
    """

    def handler(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
        return Response(status=status, data={"detail": str(message)})

    return handler


def register_handlers(
    api: SupportsExceptionHandlerRegistration,
    handlers: dict[type[Exception], ExceptionHandler],
) -> None:
    """Install a ``{exc_type: handler}`` mapping on the given Ninja API.

    Called from each app's ``AppConfig.ready`` (which imports the global ``api``
    lazily to avoid import-cycle issues).
    """
    for exc_type, handler in handlers.items():
        api.add_exception_handler(exc_type, handler)


def handle_vies_unavailable(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a VIES outage as ``{"detail": <message>, "code": <code>}`` with status 503."""
    from common.schema import VIESUnavailableErrorSchema  # noqa: PLC0415  # schema imports models

    error = t.cast(VIESUnavailableResponseError, exc)
    return Response(
        status=503,
        data=VIESUnavailableErrorSchema(detail=str(error.message), code=error.code).model_dump(mode="json"),
    )


def handle_precondition_failed(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Render a stale ``If-Match`` as ``{"detail": <message>, "code": "precondition_failed"}`` with status 412."""
    from common.schema import PreconditionFailedSchema  # noqa: PLC0415  # schema imports models

    return Response(
        status=412,
        data=PreconditionFailedSchema(
            detail=str(_("This value changed since you opened the page. Reload the page and make your change again.")),
            code="precondition_failed",
        ).model_dump(mode="json"),
    )


# Single source of truth for the exception → status mapping.
HANDLERS: dict[type[Exception], ExceptionHandler] = {
    MultiPartParserError: make_static_handler(400, "Malformed multipart body."),
    PreconditionFailedError: handle_precondition_failed,
    VIESUnavailableResponseError: handle_vies_unavailable,
}


def register() -> None:
    """Install common exception handlers on the global Ninja API (from ``CommonConfig.ready``)."""
    from api.api import api  # noqa: PLC0415

    register_handlers(api, HANDLERS)
