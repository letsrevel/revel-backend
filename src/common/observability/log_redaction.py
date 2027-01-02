"""Keep exception text and URL credentials out of the log lines of Django and Celery.

These libraries log through the standard library, so the helpers of
:mod:`common.exception_logging` apply here as a ``ProcessorFormatter`` pre-chain processor.
The formatter must set ``pass_foreign_args=True``, so the processor can format the message again.
"""

import sys
import typing as t
from collections.abc import Mapping

from common.exception_logging import error_summary, traceback_without_text

_DJANGO = "django.request"
_CELERY = "celery.app.trace"
#: Django reports a failed ``on_commit(robust=True)`` callback here.
_ON_COMMIT = "django.db.backends.base"
#: One logger for each ``SuspiciousOperation`` class. The message of the line is the exception text.
_SECURITY = "django.security."
#: Celery reports a failure outside the task body as a warning. Its message holds the exception and the traceback.
_WARNINGS = "py.warnings"
_OUTSIDE_BODY = "Exception raised outside body"
#: The event text of a line that the processor cannot redact.
FAILED_EVENT = "log_redaction_failed"


def redact_failure_text(logger: t.Any, method_name: str, event_dict: dict[str, t.Any]) -> dict[str, t.Any]:
    """Replace exception text and URL credentials in the failure lines of Django and Celery.

    It must run before ``format_exc_info``. It never raises: when it cannot redact a line, the line keeps
    its level and logger name, and gets a fixed event text without exception details.

    Args:
        logger: The wrapped logger (not used).
        method_name: The log method name (not used).
        event_dict: The event dict of a standard-library record.

    Returns:
        The redacted event dict.
    """
    args = event_dict.pop("positional_args", None)  # raw values: no line keeps them
    record = event_dict.get("_record")
    name = getattr(record, "name", None)
    if not isinstance(name, str) or not (
        name in (_DJANGO, _CELERY, _ON_COMMIT, _WARNINGS) or name.startswith(_SECURITY)
    ):
        return event_dict
    try:
        if name == _WARNINGS:
            _redact_warning(event_dict)
        else:
            _redact(name, str(getattr(record, "msg")), args, event_dict)
    except Exception:  # a log processor that raises loses the line
        for key in ("exc_info", "stack_info", "error", "exception"):
            event_dict.pop(key, None)
        event_dict["event"] = FAILED_EVENT
        event_dict["logger"] = name
    return event_dict


def _redact(name: str, template: str, args: t.Any, event_dict: dict[str, t.Any]) -> None:
    exc = _from_exc_info(event_dict.pop("exc_info", None))
    # Celery logs from inside its ``except`` block. The handled exception is the original one, also when
    # ``exc_info`` holds a picklable substitute, and also when the log call has no ``exc_info``.
    cause = (sys.exception() or exc) if name == _CELERY else exc
    if exc is not None and cause is not None:
        event_dict["error"] = error_summary(cause)
        event_dict["exception"] = traceback_without_text(cause)
    if args is None:
        raise ValueError("The formatter does not pass the message arguments.")

    text = "[exception]" if cause is None else _summary(cause)
    if name.startswith(_SECURITY) and exc is not None:
        event_dict["event"] = text  # a line without an exception has a message of its own, such as a CSRF refusal
    else:
        _rebuild_message(name, template, args, text, event_dict)


def _rebuild_message(name: str, template: str, args: t.Any, text: str, event_dict: dict[str, t.Any]) -> None:
    """Format the message again, with ``text`` in place of each exception value."""

    def clean(value: t.Any) -> t.Any:
        if isinstance(value, BaseException):
            return text
        if name == _DJANGO and isinstance(value, str):
            # Imported here: the settings import this module, and tracing loads OpenTelemetry.
            from common.observability.tracing import redact_url_value  # noqa: PLC0415

            return redact_url_value(value)
        return value

    if isinstance(args, Mapping):
        values = {key: clean(value) for key, value in args.items()}
        values.update({key: text for key in ("exc", "traceback") if key in values})
        event_dict["event"] = template % values
    elif args:
        event_dict["event"] = template % tuple(clean(value) for value in args)
    else:
        event_dict["event"] = clean(template)


def _redact_warning(event_dict: dict[str, t.Any]) -> None:
    if _OUTSIDE_BODY not in str(event_dict["event"]):
        return
    exc = sys.exception()  # Celery warns from inside its ``except`` block
    event_dict["event"] = _OUTSIDE_BODY
    if exc is not None:
        event_dict["error"] = error_summary(exc)
        event_dict["exception"] = traceback_without_text(exc)


def _from_exc_info(exc_info: t.Any) -> BaseException | None:
    """Return the exception of an ``exc_info`` value: ``True``, a tuple or an exception."""
    if isinstance(exc_info, BaseException):
        return exc_info
    if exc_info is True:
        return sys.exception()
    if not exc_info:
        return None
    exc: BaseException | None = exc_info[1]
    if exc is not None and exc.__traceback__ is None:
        exc = exc.with_traceback(exc_info[2])
    return exc


def _summary(exc: BaseException) -> str:
    """Describe ``exc`` for a message. A Celery ``Retry`` or ``Reject`` also names the exception it holds."""
    from celery.exceptions import Reject, Retry  # noqa: PLC0415

    if isinstance(exc, Retry):
        label, inner = f"Retry {exc.humanize()}", exc.exc
    elif isinstance(exc, Reject):
        label, inner = "Reject", getattr(exc, "reason", None)
    else:
        return error_summary(exc)
    return f"{label}: {error_summary(inner)}" if isinstance(inner, BaseException) else label
