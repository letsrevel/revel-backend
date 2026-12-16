"""Optimistic concurrency with ETag and If-Match (#1777).

The pattern:

- A GET route sends ``ETag: "<version>"``. The version is ``updated_at`` in integer microseconds.
- An update route reads the optional ``If-Match`` header and passes it to the service.
- The service passes it to ``update_db_instance``. That function compares it with the row under the row lock.
- A mismatch raises ``PreconditionFailedError``. The client gets HTTP 412 with code ``precondition_failed``.
- A request without ``If-Match`` is not checked, so old clients keep working.
- The ETag is strong. A weak ``W/`` prefix is ignored, because Cloudflare weakens ETags on the way out.
- The proxy chain (Caddy ``encode``, then Cloudflare) also adds a coding suffix to the ETag of a compressed
  response, for example ``"123-gzip"``. One trailing ``-gzip``, ``-zstd``, ``-br`` or ``-deflate`` is ignored.
- A model opts in to a stable version with ``TimeStampedModel.version_exempt_fields``.
  Counters and derived paths that tasks write then do not change the ETag.
"""

import calendar
import re

from django.db import models

from common.exceptions import PreconditionFailedError

# Our versions are pure digits, so a trailing content-coding suffix added by a proxy is safe to drop.
_CODING_SUFFIX = re.compile(r"-(?:gzip|zstd|br|deflate)$")


def version_of(instance: models.Model) -> str:
    """Return the version of a row as a string: ``updated_at`` in integer microseconds (UTC)."""
    updated_at = getattr(instance, "updated_at", None)
    if updated_at is None:
        raise ValueError("The instance has no updated_at value, so it has no version.")
    return str(calendar.timegm(updated_at.utctimetuple()) * 10**6 + updated_at.microsecond)


def etag_for(instance: models.Model) -> str:
    """Return the strong ETag header value of a row, for example ``'"1767225600000000"'``."""
    return f'"{version_of(instance)}"'


def if_match_matches(header: str, instance: models.Model) -> bool:
    """Return True when an ``If-Match`` header value matches the current version of the row.

    The header is a comma-separated list. Each item may have a ``W/`` prefix, quotes and one trailing
    content-coding suffix (``-gzip``, ``-zstd``, ``-br``, ``-deflate``). All of them are ignored.
    ``*`` matches any row that exists.
    """
    current = version_of(instance)
    for item in header.split(","):
        value = item.strip()
        if value == "*":
            return True
        if value[:2] in ("W/", "w/"):
            value = value[2:]
        if _CODING_SUFFIX.sub("", value.strip('"')) == current:
            return True
    return False


def check_if_match(instance: models.Model, if_match: str | None) -> None:
    """Raise ``PreconditionFailedError`` when ``if_match`` is set and does not match the row.

    A missing or empty header is a no-op. This keeps clients that do not send the header working.
    """
    if if_match is None or not if_match.strip():
        return
    if not if_match_matches(if_match, instance):
        raise PreconditionFailedError


__all__ = ["PreconditionFailedError", "check_if_match", "etag_for", "if_match_matches", "version_of"]
