"""Exception handlers for the API."""

import json
import traceback
import typing as t

import structlog
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja.responses import Response

logger = structlog.get_logger(__name__)


def _roll_back_the_request() -> None:
    """Mark the request transaction (``ATOMIC_REQUESTS``) for rollback, so it saves and sends nothing.

    Ninja handles the exception inside the view, so the request block sees a normal return and would commit the
    writes made before the failure and run the request's ``on_commit`` callbacks. The guard skips a caller that is
    not in a transaction.
    """
    if transaction.get_connection().in_atomic_block:
        transaction.set_rollback(True)


def handle_general_exception(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Handle a general exception.

    Logs the exception to the observability stack (Loki) with full context.
    Alerts should be configured in Grafana based on error rates and patterns.

    The request saves nothing: its writes are rolled back and its ``on_commit`` callbacks do not run (#1627).
    A handler that an app maps to a status keeps the request's writes.

    Args:
        request: The incoming HTTP request.
        exc: The exception.

    Returns:
        The response.
    """
    # Parse JSON payload if present (for better debugging context)
    json_payload = None
    if request.method in ("POST", "PUT", "PATCH") and request.headers.get("Content-Type") == "application/json":
        try:
            json_payload = obfuscate(json.loads(request.body))
        except Exception:  # pragma: no cover
            json_payload = None

    # Log to observability stack with full context.
    # Pass the exception instance to ``exc_info`` (not ``True``) so structlog's
    # ``format_exc_info`` processor pulls the traceback from ``exc.__traceback__``.
    # ``exc_info=True`` relies on ``sys.exc_info()`` being populated, which is not
    # guaranteed by the time Ninja's exception dispatch reaches this handler.
    # We also emit the formatted traceback as an explicit ``traceback`` field as a
    # belt-and-braces safety net: if anything downstream drops the ``exception``
    # key (custom processors, renderers, etc.), the stacktrace is still visible.
    exc_instance = exc if isinstance(exc, BaseException) else None
    formatted_tb = "".join(traceback.format_exception(exc_instance)) if exc_instance else None

    logger.error(
        "unhandled_exception",
        exc_info=exc_instance,
        traceback=formatted_tb,
        method=request.method,
        path=request.path,
        user_id=str(request.user.id) if getattr(request, "user", None) and hasattr(request.user, "id") else None,
        headers=obfuscate(dict(request.headers)),
        query_params=obfuscate(request.GET.dict()),
        post_params=obfuscate(request.POST.dict() if request.method == "POST" else {}),
        json_payload=json_payload,
        exception_type=type(exc).__name__,
        exception_message=str(exc),
    )

    _roll_back_the_request()

    # Return response
    data = {"detail": str(_("Internal Server Error."))}
    if settings.DEBUG:  # pragma: no cover
        data["traceback"] = traceback.format_exc()

    return Response(status=500, data=data)


DEADLOCK_SQLSTATE = "40P01"
#: A lock wait that hit ``lock_timeout`` (or ``NOWAIT``): as retryable as a deadlock (#1911).
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
RETRYABLE_SQLSTATES = frozenset({DEADLOCK_SQLSTATE, LOCK_NOT_AVAILABLE_SQLSTATE})
DEADLOCK_CODE = "concurrent_change"


def handle_operational_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Answer a Postgres deadlock or lock timeout with a retryable 409; any other database error stays a logged 500.

    Postgres stops one transaction of a deadlock. Ninja handles the error inside the view, so the request
    transaction (``ATOMIC_REQUESTS``) would still commit: the writes before an inner savepoint, and the request's
    ``on_commit`` callbacks. So the handler marks the request transaction for rollback: nothing of the request is
    saved or sent, and the client can send it again. The row locks of the series pass coverage checks have one
    documented deadlock case (#1618). The 500 of another database error rolls back too (#1627).

    Returns:
        ``{"detail": <message>, "code": "concurrent_change"}`` with status 409, or the general 500.
    """
    cause = getattr(exc, "__cause__", None)
    # psycopg3 exposes the SQLSTATE as ``sqlstate``; psycopg2 called it ``pgcode``.
    if not RETRYABLE_SQLSTATES & {getattr(cause, "sqlstate", None), getattr(cause, "pgcode", None)}:
        return handle_general_exception(request, exc)
    _roll_back_the_request()
    logger.warning("deadlock_retryable", method=request.method, path=request.path)
    detail = str(_("Another change to the same item happened at the same time. Please try again."))
    return Response(status=409, data={"detail": detail, "code": DEADLOCK_CODE})


def handle_django_validation_error(request: HttpRequest, exc: Exception | t.Type[Exception]) -> Response:
    """Handle a validation error.

    This is the last-resort, app-agnostic fallback for Django ``full_clean``
    violations that no app's own handler claims. App-specific ``ValidationError``
    subclasses self-register in their app and win by MRO before reaching here.

    Args:
        request: The incoming HTTP request.
        exc: The exception.
    """
    validation_error = t.cast(ValidationError, exc)
    if hasattr(validation_error, "error_dict"):
        error_dict = {k: [ee for e in v for ee in e] for k, v in validation_error.error_dict.items()}
        codes = {k: [e.code for e in v] for k, v in validation_error.error_dict.items()}
    else:
        # String/list-form ValidationErrors carry only ``error_list`` (no
        # ``error_dict``); group their messages under the non-field key so this
        # last-resort handler never raises on a valid ValidationError shape.
        error_dict = {NON_FIELD_ERRORS: list(validation_error.messages)}
        codes = {NON_FIELD_ERRORS: [e.code for e in validation_error.error_list]}
    logger.warning(
        "validation_error",
        method=request.method,
        path=request.path,
        user_id=str(request.user.id) if getattr(request, "user", None) and hasattr(request.user, "id") else None,
        errors=codes,  # not the messages: they can quote the input
    )
    return Response(status=400, data={"errors": error_dict})


# Also the credential query params redacted from traces (#1042): signed-URL signatures, OAuth
# callback codes and org/event access tokens, which the unhandled-exception log records.
SENSITIVE_KEYS = {
    "password",
    "token",
    "x-api-key",
    "authorization",
    "authentication",
    "sig",
    "code",
    "ot",
    "et",
    "refresh",
    "refresh_token",
    "access",
    "access_token",
    "x-event-token",  # an invitation link
    "event_token",
    "day_member",  # name and email of the other person of a ticket (#2072)
    "note",  # free text that a person typed (#2116)
    "pronouns",
    "first_name",
    "last_name",
    "answer",  # the free text of a questionnaire answer (#2118)
}


def _mask(value: t.Any) -> t.Any:
    if isinstance(value, dict):
        return obfuscate(value)
    if isinstance(value, list):
        return [_mask(item) for item in value]
    return value


def obfuscate(data: dict[str, t.Any]) -> dict[str, t.Any]:
    """Obfuscate sensitive data in payloads and headers, at every depth. The input does not change."""
    return {key: "********" if key.lower() in SENSITIVE_KEYS else _mask(value) for key, value in data.items()}
