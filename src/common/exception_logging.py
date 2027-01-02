"""Describe an exception in a log line without its text.

An exception text can quote the value that caused it. Use these helpers in failure logs:

    logger.error("thing_failed", error=error_summary(exc), exception=traceback_without_text(exc))

Use the field names ``error`` and ``exception``: Alloy ships only the fields that it lists, and it lists these two.
Do not pass ``exc_info`` as well, and do not call ``logger.exception``: both print the exception text.
"""

import re
import traceback
import typing as t

#: Log label -> attribute path. Stripe, Cloudflare, HTTP, SMTP and database errors carry these machine-readable values.
_DETAILS = {
    "code": ("code",),
    "param": ("param",),
    "status": ("http_status", "status_code", "smtp_code", "response.status_code"),
    "request_id": ("request_id",),
    # Database errors (psycopg). The names come from ``diag`` only: they are schema identifiers.
    "sqlstate": ("sqlstate",),
    "constraint": ("diag.constraint_name",),
    "table": ("diag.table_name",),
    "column": ("diag.column_name",),
}
_IDENTIFIER = re.compile(r"[\w.\[\]-]{1,100}", re.ASCII)
_MAX_CHAIN = 10


def _read(exc: BaseException, path: str) -> str | None:
    """Return the value at ``path`` when it is an integer or a plain identifier. Never raises."""
    value: t.Any = exc
    try:
        for name in path.split("."):
            value = getattr(value, name, None)
        if isinstance(value, int):
            return str(int(value))
        if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
            return str.__str__(value)
    except Exception:  # an attribute can be a property that fails, and a failure log must not fail
        return None
    return None


def _describe(exc: BaseException) -> str:
    parts = [type(exc).__name__]
    for label, paths in _DETAILS.items():
        value = next((found for path in paths if (found := _read(exc, path)) is not None), None)
        if value is not None:
            parts.append(f"{label}={value}")
    return " ".join(parts)


def _chain(exc: BaseException, *, with_context: bool) -> list[BaseException]:
    """Return ``exc`` and the exceptions that led to it, newest first."""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < _MAX_CHAIN and not any(current is seen for seen in chain):
        chain.append(current)
        cause = current.__cause__
        if cause is None and with_context and not current.__suppress_context__:
            cause = current.__context__
        current = cause
    return chain


def error_summary(exc: BaseException) -> str:
    """Return the type name and the error codes of ``exc`` and of its explicit causes, never the text.

    Example: ``StripeRefundFailed from CardError code=card_declined status=402 request_id=req_1``.
    """
    return " from ".join(_describe(item) for item in _chain(exc, with_context=False))


def traceback_without_text(exc: BaseException) -> str:
    """Return the traceback of ``exc`` and of the exceptions that led to it, oldest first, without their texts."""
    return "\n".join(
        "Traceback (most recent call last):\n" + "".join(traceback.format_tb(item.__traceback__)) + _describe(item)
        for item in reversed(_chain(exc, with_context=True))
    )
