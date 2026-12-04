"""Generic signed webhook provider (Standard Webhooks scheme).

Each event is sent as one JSON POST to a URL the organization chooses. The request carries ``webhook-id``,
``webhook-timestamp`` and ``webhook-signature`` headers. The secret lives in the encrypted credentials.
It never goes into a log, an exception message, a task argument or a delivery row.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import typing as t
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from django.utils import timezone

from webhooks.providers.base import fixed_headers, parse_retry_after, truncate
from webhooks.types import Classified, InvalidCredentialsError, Outcome, OutgoingRequest, RenderedItem

SECRET_PREFIX = "whsec_"
SECRET_BYTES = 32
MAX_URL_LENGTH = 2048
SIGNATURE_VERSION = "v1"
_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")


def _invalid(what: str) -> InvalidCredentialsError:
    return InvalidCredentialsError(f"Invalid generic credentials: {what}")


def new_secret() -> str:
    """Return a new signing secret: ``whsec_`` and the standard base64 of 32 random bytes."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(SECRET_BYTES)).decode()


def _secret_key(secret: str) -> bytes:
    """Return the HMAC key of a secret.

    Raises:
        ValueError: The secret has the wrong shape. The message never holds the secret.
    """
    if not isinstance(secret, str) or not secret.startswith(SECRET_PREFIX):
        raise ValueError("secret has the wrong shape")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX) :], validate=True)
    except binascii.Error, ValueError:
        raise ValueError("secret has the wrong shape") from None
    if len(key) != SECRET_BYTES:
        raise ValueError("secret has the wrong shape")
    return key


def sign(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """Return the ``v1,<base64>`` signature of ``<msg_id>.<timestamp>.<body>``."""
    digest = hmac.new(_secret_key(secret), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return f"{SIGNATURE_VERSION},{base64.b64encode(digest).decode()}"


def _parse_aware(value: object) -> datetime | None:
    """Parse an ISO-8601 string with an offset. Return None when it is not a string, not valid, or naive."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def previous_secret_expired(creds: t.Mapping[str, t.Any], now: datetime) -> bool:
    """Return True when the credentials hold a previous secret that is not valid any more (fail closed).

    A previous secret is valid only while ``previous_valid_until`` is an aware ISO-8601 time after ``now``.
    A missing, unparsable or naive end time counts as expired.
    """
    if creds.get("previous_secret") is None and creds.get("previous_valid_until") is None:
        return False
    until = _parse_aware(creds.get("previous_valid_until"))
    return until is None or now >= until


def _check_url(url: object) -> str:
    """Check the target URL rules (at save time and at send time). Return the URL."""
    if not isinstance(url, str) or not url:
        raise _invalid("url is required")
    if len(url) > MAX_URL_LENGTH:
        raise _invalid("url is too long")
    if _CONTROL.search(url):
        raise _invalid("url is malformed")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise _invalid("url is malformed") from None
    if parts.scheme.lower() != "https":
        raise _invalid("url must use https")
    if "@" in parts.netloc:
        raise _invalid("url must not contain user information")
    if port not in (None, 443):
        raise _invalid("url must use the default port")
    if "#" in url:
        raise _invalid("url must not contain a fragment")
    if not parts.hostname:
        raise _invalid("url host is required")
    return url


def _check_secret(value: object, name: str) -> str:
    try:
        _secret_key(t.cast(str, value))
    except ValueError:
        raise _invalid(f"{name} has the wrong shape") from None
    return t.cast(str, value)


class GenericProvider:
    """Send each event as signed JSON to the URL of the destination."""

    key = "generic"
    max_items_per_claim = 1  # The timestamp and signature are per request, and sends run one after the other.

    def validate_credentials(self, creds: dict[str, t.Any]) -> dict[str, t.Any]:
        """Check the URL rules and the shape of the server-owned secret keys. Return the normalised credentials."""
        url = _check_url(creds.get("url"))
        secret = _check_secret(creds.get("secret"), "secret")
        previous = creds.get("previous_secret")
        until = creds.get("previous_valid_until")
        if (previous is None) != (until is None):
            raise _invalid("previous secret and its end time go together")
        if previous is not None:
            _check_secret(previous, "previous secret")
            if _parse_aware(until) is None:
                raise _invalid("previous secret end time is not valid")
        return {"url": url, "secret": secret, "previous_secret": previous, "previous_valid_until": until}

    def target_hint(self, creds: dict[str, t.Any]) -> str:
        """Return the host only. The path and the query can hold a token."""
        return truncate(urlsplit(str(creds["url"])).hostname or "", 64)

    def build_requests(self, creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> list[OutgoingRequest]:
        """Build one signed request per item. The timestamp is taken now, so each attempt has a fresh one.

        Raises:
            InvalidCredentialsError: The URL or the secret is not valid. The message holds no value.
        """
        url = _check_url(creds.get("url"))
        secret = _check_secret(creds.get("secret"), "secret")
        now = timezone.now()
        timestamp = str(int(now.timestamp()))
        previous = creds.get("previous_secret")
        use_previous = isinstance(previous, str) and not previous_secret_expired(creds, now)
        requests = []
        for delivery_id, item in items:
            if item.envelope is None:
                raise _invalid("item has no envelope")
            body = json.dumps(item.envelope, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
            msg_id = f"msg_{delivery_id.hex}"
            signatures = [sign(secret, msg_id, timestamp, body)]
            if use_previous:
                try:
                    signatures.append(sign(t.cast(str, previous), msg_id, timestamp, body))
                except ValueError:
                    pass  # A malformed previous secret is dropped: only the current secret signs.
            requests.append(
                OutgoingRequest(
                    url=url,
                    body=body,
                    headers={
                        **fixed_headers("application/json"),
                        "webhook-id": msg_id,
                        "webhook-timestamp": timestamp,
                        "webhook-signature": " ".join(signatures),
                    },
                    delivery_ids=(delivery_id,),
                )
            )
        return requests

    def classify(self, status_code: int, headers: httpx.Headers, body: bytes) -> Classified:
        """Classify a response by status only. The body is never read."""
        if 200 <= status_code < 300:
            return Classified(Outcome.SUCCESS)
        if status_code == 429:
            return Classified(Outcome.RATE_LIMITED, parse_retry_after(headers.get("Retry-After")))
        if status_code == 410:
            return Classified(Outcome.GONE)
        return Classified(Outcome.RETRY)
