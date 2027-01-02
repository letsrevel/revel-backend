"""Observability settings for Revel.

Configures:
- Structlog (structured logging with JSON output to stdout, scraped by Alloy)
- OpenTelemetry (distributed tracing for Tempo)
- Prometheus (metrics collection)
- Pyroscope (continuous profiling - DISABLED due to SDK incompatibility)
"""

import itertools
import re
import typing as t

import structlog
from decouple import config

from common.observability.log_redaction import redact_failure_text

from .base import DEBUG, DEPLOYMENT_ENVIRONMENT, VERSION

# Observability toggle (FEATURE_OBSERVABILITY) lives in features.py, which is imported
# before this module. The legacy ENABLE_OBSERVABILITY env var is still honoured there as a
# deprecated alias. Read the toggle via ``settings.FEATURE_OBSERVABILITY``.

# Sampling configuration
TRACING_SAMPLE_RATE = config("TRACING_SAMPLE_RATE", default=1.0 if DEBUG else 0.1, cast=float)

# Service identification
SERVICE_NAME = config("SERVICE_NAME", default="revel")
SERVICE_VERSION = VERSION

# OpenTelemetry configuration
OTEL_EXPORTER_OTLP_ENDPOINT = config("OTEL_EXPORTER_OTLP_ENDPOINT", default="http://localhost:4318")
OTEL_EXPORTER_OTLP_PROTOCOL = config("OTEL_EXPORTER_OTLP_PROTOCOL", default="http/protobuf")

# Pyroscope: disabled (SDK incompatible with Grafana Pyroscope 1.6+)

# Prometheus configuration
PROMETHEUS_EXPORT_MIGRATIONS = False  # Don't export migration metrics


# Structlog configuration
# Email mask. ``_EMAIL_AT`` finds each "@", also full-width, URL-encoded ("%40") and encoded again ("%2540").
# ``=``, ``/`` and ``?`` are legal in a local part, but they end it here: in a log line they are URL syntax.
_EMAIL_AT = re.compile(r"[@\uff20\ufe6b]|%(?:25)*40")
_EMAIL_LOCAL = re.compile(r"[\w.+'%!#$&*^`{|}~-]*")
_EMAIL_DOT = re.compile(r"\.|%(?:25)*2[Ee]")
_EMAIL_DOMAIN = re.compile(rf"\[[\w.:]+\]?|[\w-]+(?:(?:{_EMAIL_DOT.pattern})[\w-]+)*")
# Between two addresses that touch, these characters separate them. They are not the start of the second one.
_EMAIL_GLUE = re.compile(r"[!#$&*^`{|}~]*")


def _mask_emails(text: str) -> str:
    """Replace each email address in ``text`` with ``[EMAIL]``.

    From each at sign, expand left over the local part and right over the domain. The left step never goes
    back past the previous at sign or address, so each character is read a fixed number of times.
    """
    parts: list[str] = []
    masked_to = 0  # the end of the last masked address
    left_limit = 0
    chain_start: int | None = None  # set for "a@b" in "a@b@c.com": the whole chain is one address
    ats = list(_EMAIL_AT.finditer(text))
    for at, next_at in itertools.zip_longest(ats, ats[1:]):
        if chain_start is not None:
            start = chain_start
        else:
            # A regex cannot run backwards, so match the reversed text.
            local = t.cast(re.Match[str], _EMAIL_LOCAL.match(text[left_limit : at.start()][::-1]))
            start = at.start() - local.end()
            if masked_to and start == masked_to:
                start = t.cast(re.Match[str], _EMAIL_GLUE.match(text, start, at.start())).end()
        left_limit = at.end()
        if start == at.start():
            # No local part: a handle such as "@revel_bot". But in "%40@x.com" the encoded at sign is the local part.
            if at[0].startswith("%") and next_at and _EMAIL_LOCAL.fullmatch(text, at.end(), next_at.start()):
                chain_start = start
            continue
        domain = _EMAIL_DOMAIN.match(text, at.end())
        if domain is None:
            # "jane%40@x.com": only local-part characters up to the next at sign, so the address continues there.
            if next_at and _EMAIL_LOCAL.fullmatch(text, at.end(), next_at.start()):
                chain_start = start
                continue
            if chain_start is None:
                continue
        end = domain.end() if domain else at.start()
        chain_start = None
        # An encoded at sign, or a domain without a dot, directly before another at sign is part of a local part.
        part_of_local = domain and (at[0].startswith("%") or not _EMAIL_DOT.search(domain[0]))
        if part_of_local and _EMAIL_AT.match(text, end):
            chain_start = start
            continue
        parts += (text[masked_to:start], "[EMAIL]")
        masked_to = left_limit = end
    return "".join(parts) + text[masked_to:]


def scrub_pii(logger: t.Any, method_name: str, event_dict: dict[str, t.Any]) -> dict[str, t.Any]:
    """Scrub PII from log events.

    Redacts sensitive fields like passwords, card numbers, SSN, etc. Masks email-shaped
    text in every string value (also inside nested dicts, lists and tuples), whatever the key.
    """
    # Fields to completely redact
    sensitive_keys = [
        "password",
        "password2",
        "password_confirmation",
        "old_password",
        "new_password",
        "card_number",
        "cvv",
        "card_cvc",
        "cvc",
        "ssn",
        "social_security_number",
        "social_security",
        "secret",
        "api_key",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
    ]

    def _scrub_value(value: t.Any) -> t.Any:
        # Mask email-shaped substrings in every string, whatever the key name.
        if isinstance(value, str):
            return _mask_emails(value)
        if isinstance(value, dict):
            return _scrub_dict(value)
        if isinstance(value, (list, tuple)):
            items = [_scrub_value(item) for item in value]
            if isinstance(value, list):
                return items
            return type(value)(*items) if hasattr(value, "_fields") else tuple(items)
        return value

    # Recursively scrub nested dicts
    def _scrub_dict(d: dict[str, t.Any]) -> dict[str, t.Any]:
        for key in list(d.keys()):
            if any(sensitive in str(key).lower() for sensitive in sensitive_keys):
                d[key] = "[REDACTED]"
            else:
                d[key] = _scrub_value(d[key])
        return d

    return _scrub_dict(event_dict)


def add_app_context(logger: t.Any, method_name: str, event_dict: dict[str, t.Any]) -> dict[str, t.Any]:
    """Add application-level context to all log events."""
    event_dict["service"] = SERVICE_NAME
    event_dict["version"] = SERVICE_VERSION
    event_dict["environment"] = DEPLOYMENT_ENVIRONMENT
    return event_dict


# Structlog processors for structlog-native loggers.
#
# The chain must NOT end with a renderer: these loggers hand their event dict to
# the stdlib logging machinery, whose ``ProcessorFormatter`` (see LOGGING below)
# does the one and only JSON rendering. Ending with ``JSONRenderer()`` here used
# to double-render every structlog-native line: the formatter received an
# already-serialized JSON string as the ``event``, re-applied the foreign chain
# (second timestamp, contextvars duplicated at the top level) and wrapped it in
# a second JSON object — so Loki stored ``{"event": "{\"status_code\": ...}"}``
# and Alloy could neither promote ``status_code``/``user_id`` nor reduce the
# line to the message. ``wrap_for_formatter`` passes the dict through intact.
STRUCTLOG_PROCESSORS = [
    structlog.contextvars.merge_contextvars,  # Merge context variables
    structlog.stdlib.add_logger_name,  # Add logger name
    structlog.stdlib.add_log_level,  # Add log level
    structlog.stdlib.PositionalArgumentsFormatter(),  # Format positional args
    structlog.processors.TimeStamper(fmt="iso"),  # Add ISO timestamp
    structlog.processors.StackInfoRenderer(),  # Render stack info
    structlog.processors.format_exc_info,  # Format exceptions
    structlog.processors.UnicodeDecoder(),  # Decode unicode
    add_app_context,  # Add service/version/environment
    scrub_pii,  # Scrub PII before serialization
    structlog.stdlib.ProcessorFormatter.wrap_for_formatter,  # Hand off to ProcessorFormatter (renders JSON once)
]

# Processors for foreign loggers (Django, Celery, etc.)
# ``format_exc_info`` is required so standard-library ``log.error(..., exc_info=...)``
# calls (e.g. Django's ``django.request`` logger on unhandled 500s) emit the
# traceback as a serializable ``exception`` field rather than dropping it.
FOREIGN_PRE_CHAIN = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso"),
    redact_failure_text,  # before format_exc_info: Django and Celery lines hold no exception text
    structlog.processors.format_exc_info,
    add_app_context,
    scrub_pii,
]

# Structlog configuration
structlog.configure(
    processors=STRUCTLOG_PROCESSORS,  # type: ignore[arg-type]
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)


# Django logging configuration (structlog JSON to stdout, Alloy scrapes from Docker)
LOGGING_HANDLERS: dict[str, dict[str, t.Any]] = {
    "console": {
        "class": "logging.StreamHandler",
        "formatter": "json",
    },
}

# Add file handler for warnings and above when in DEBUG mode
if DEBUG:
    LOGGING_HANDLERS["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": "revel.log",
        "maxBytes": 10 * 1024 * 1024,  # 10MB
        "backupCount": 5,
        "formatter": "json",
        "level": "WARNING",
    }

# Determine handlers based on environment
DEFAULT_HANDLERS = ["console", "file"] if DEBUG else ["console"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": structlog.stdlib.ProcessorFormatter,
            "processor": structlog.processors.JSONRenderer(),
            "foreign_pre_chain": FOREIGN_PRE_CHAIN,
            "pass_foreign_args": True,  # redact_failure_text formats some messages again, then drops them
        },
    },
    "handlers": LOGGING_HANDLERS,
    "root": {
        "handlers": DEFAULT_HANDLERS,
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": DEFAULT_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        # Django logs unhandled exceptions in views (incl. admin) to ``django.request``
        # with ``exc_info``. Without this entry, Django's default config sends them to
        # ``mail_admins`` only — so 500s outside the Ninja API would never reach Loki.
        #
        # Level is ERROR (not WARNING) on purpose: Django's ``log_response`` emits 5xx at
        # ERROR (with ``exc_info``) and 4xx at WARNING, and django-ninja-extra's access
        # logger is *also* ``django.request`` (logs 4xx/5xx at WARNING). At WARNING this
        # logger duplicated our own structured ``request_finished`` middleware log for every
        # 4xx — e.g. a bare ``Not Found: /path`` with no request context (see #480). ERROR
        # keeps exactly what this entry exists for (admin/non-API 500 tracebacks) and drops
        # the redundant 4xx noise; API 500s are still captured separately by
        # ``handle_general_exception`` (structlog, full traceback).
        "django.request": {
            "handlers": DEFAULT_HANDLERS,
            "level": "ERROR",
            "propagate": False,
        },
        "django.server": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",  # Suppress runserver request logs (we emit our own)
            "propagate": False,
        },
        "gunicorn.access": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",  # Suppress gunicorn access logs (we emit our own via middleware)
            "propagate": False,
        },
        "django.db.backends": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",  # Only log slow queries/errors
            "propagate": False,
        },
        "celery": {
            "handlers": DEFAULT_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "urllib3": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",  # Reduce noise from HTTP libraries
            "propagate": False,
        },
        # httpx and httpcore log request lines with the full URL, and a webhook URL can contain a token.
        "httpx": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",
            "propagate": False,
        },
        "httpcore": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",
            "propagate": False,
        },
        # Reduce noise from verbose libraries
        "silk.middleware": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",  # Silk is very noisy - only warnings/errors
            "propagate": False,
        },
        "silk.model_factory": {
            "handlers": DEFAULT_HANDLERS,
            "level": "ERROR",  # Even noisier - only errors
            "propagate": False,
        },
        "asyncio": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",
            "propagate": False,
        },
        "multipart": {
            "handlers": DEFAULT_HANDLERS,
            "level": "WARNING",
            "propagate": False,
        },
    },
}
