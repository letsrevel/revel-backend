"""Pushover provider."""

import json
import re
import time
import typing as t
from urllib.parse import urlencode
from uuid import UUID

import httpx

from common.safe_http import safe_request
from webhooks.providers.base import fixed_headers, parse_retry_after, truncate
from webhooks.types import Classified, InvalidCredentialsError, Outcome, OutgoingRequest, RenderedItem

MESSAGES_URL = "https://api.pushover.net/1/messages.json"
VALIDATE_URL = "https://api.pushover.net/1/users/validate.json"
ALLOWED_HOSTS = frozenset({"api.pushover.net"})
_TOKEN = re.compile(r"[A-Za-z0-9]{30}")
MIN_PRIORITY, MAX_PRIORITY = -2, 1  # 2 (emergency) needs a retry and expire; we do not support it.
MAX_TITLE = 250
MAX_MESSAGE = 1024
MAX_URL = 512
_LINE_LIMIT = 200
_FORM = "application/x-www-form-urlencoded"


def _app_reset_seconds(value: str | None) -> float | None:
    """Return the seconds until ``X-Limit-App-Reset`` (a Unix timestamp), or None when it is bad or past."""
    try:
        remaining = int(value or "") - time.time()
    except ValueError, OverflowError:  # Not a number, or too large for a float.
        return None
    return remaining if remaining > 0 else None


def _invalid(what: str) -> InvalidCredentialsError:
    return InvalidCredentialsError(f"Invalid Pushover credentials: {what}")


def _single_message(item: RenderedItem) -> str:
    lines = [item.description] if item.description else []
    lines += [f"{name}: {value}" for name, value in item.fields]
    return truncate("\n".join(lines), MAX_MESSAGE) or truncate(item.title, MAX_MESSAGE)


def _multi_message(items: list[RenderedItem]) -> str:
    lines = [f"• {truncate(i.title, _LINE_LIMIT)}" for i in items]
    message = "\n".join(lines)
    if len(message) <= MAX_MESSAGE:
        return message
    for keep in range(len(lines) - 1, -1, -1):
        suffix = f"… and {len(lines) - keep} more"
        candidate = "\n".join([*lines[:keep], suffix])
        if len(candidate) <= MAX_MESSAGE:
            return candidate
    return truncate(message, MAX_MESSAGE)  # pragma: no cover - the suffix alone is always short enough


class PushoverProvider:
    """Send the events of a claim as one Pushover notification; a standalone item goes alone."""

    key = "pushover"
    max_items_per_claim = 20

    def validate_credentials(self, creds: dict[str, t.Any]) -> dict[str, t.Any]:
        """Validate the tokens and the priority. Return the normalised credentials."""
        for name in ("app_token", "user_key"):
            value = creds.get(name)
            if not (isinstance(value, str) and _TOKEN.fullmatch(value)):
                raise _invalid(f"{name} must be 30 letters or digits")
        priority = creds.get("priority", 0)
        if not isinstance(priority, int) or isinstance(priority, bool) or not MIN_PRIORITY <= priority <= MAX_PRIORITY:
            raise _invalid("priority must be an integer from -2 to 1")
        return {"app_token": creds["app_token"], "user_key": creds["user_key"], "priority": priority}

    def target_hint(self, creds: dict[str, t.Any]) -> str:
        """Return the last 4 characters of the user key."""
        return f"pushover …{str(creds['user_key'])[-4:]}"

    def build_requests(self, creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> list[OutgoingRequest]:
        """Build one request for all items. A standalone item (a summary) gets a request of its own."""
        alone = [[entry] for entry in items if entry[1].standalone]
        rest = [entry for entry in items if not entry[1].standalone]
        return [self._request(creds, group) for group in (*alone, rest) if group]

    @staticmethod
    def _request(creds: dict[str, t.Any], items: list[tuple[UUID, RenderedItem]]) -> OutgoingRequest:
        rendered = [item for _, item in items]
        form: dict[str, str | int] = {"token": creds["app_token"], "user": creds["user_key"]}
        if len(rendered) == 1:
            item = rendered[0]
            form["title"] = truncate(item.title, MAX_TITLE)
            form["message"] = _single_message(item)
            if item.url and len(item.url) <= MAX_URL:
                form["url"] = item.url
        else:
            form["title"] = f"{len(rendered)} Revel events"
            form["message"] = _multi_message(rendered)
        form["priority"] = int(creds.get("priority", 0))
        return OutgoingRequest(
            url=MESSAGES_URL,
            body=urlencode(form).encode(),
            headers=fixed_headers(_FORM),
            delivery_ids=tuple(d for d, _ in items),
            allowed_hosts=ALLOWED_HOSTS,
        )

    def classify(self, status_code: int, headers: httpx.Headers, body: bytes) -> Classified:
        """Classify a Pushover response."""
        if 200 <= status_code < 300:
            return Classified(Outcome.SUCCESS)
        if status_code == 429:
            retry_after = parse_retry_after(headers.get("Retry-After"))
            if retry_after is None:
                retry_after = _app_reset_seconds(headers.get("X-Limit-App-Reset"))
            return Classified(Outcome.RATE_LIMITED, retry_after)
        if status_code == 400:
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if isinstance(data, dict) and "invalid" in (data.get("token"), data.get("user")):
                return Classified(Outcome.GONE)
        if 400 <= status_code < 500:
            return Classified(Outcome.PERMANENT)
        return Classified(Outcome.RETRY)


def validate_pushover_credentials(creds: dict[str, t.Any]) -> None:
    """Ask Pushover if the token and the user key are valid. Call it when a destination is saved.

    Raises:
        InvalidCredentialsError: Pushover rejected the credentials.
        SafeHTTPError: The request failed (network, timeout, blocked target). It propagates.
    """
    response = safe_request(
        "POST",
        VALIDATE_URL,
        headers=fixed_headers(_FORM),
        content=urlencode({"token": creds["app_token"], "user": creds["user_key"]}).encode(),
        allowed_hosts=ALLOWED_HOSTS,
    )
    try:
        ok = response.status_code == 200 and json.loads(response.body).get("status") == 1
    except ValueError, AttributeError:
        ok = False
    if not ok:
        raise InvalidCredentialsError("Pushover rejected the credentials")
