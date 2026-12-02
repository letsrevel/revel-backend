"""Shared builders for the delivery tests."""

import json
import typing as t
from datetime import datetime, timedelta

import httpx

from common.safe_http import ResolvedTarget, SafeResponse
from webhooks.models import Delivery, Destination, OutboundEvent

SECRET = "tok_SECRET_abc123"
URL = f"https://discord.com/api/webhooks/123456/{SECRET}"


def make_destination(
    scope: str = Destination.Scope.OPERATOR, organization: t.Any = None, **kwargs: t.Any
) -> Destination:
    """Create a Discord destination that subscribes to ``test.ping``."""
    fields: dict[str, t.Any] = {"event_types": ["test.ping"], "name": "d", "provider": Destination.Provider.DISCORD}
    fields.update(kwargs)
    dest = Destination(scope=scope, organization=organization, **fields)
    dest.set_credentials({"url": URL})
    dest.save()
    return dest


def make_delivery(destination: Destination, message: str = "hello", **kwargs: t.Any) -> Delivery:
    """Create an event and its delivery for ``destination``."""
    event = OutboundEvent.objects.create(
        type="test.ping",
        organization=destination.organization,
        payload={"message": message},
        dedup_key=f"k-{OutboundEvent.objects.count()}-{message}",
    )
    return Delivery.objects.create(event=event, destination=destination, **kwargs)


def make_deliveries(destination: Destination, count: int) -> list[Delivery]:
    """Create ``count`` due deliveries."""
    return [make_delivery(destination, message=f"m{i}") for i in range(count)]


def response(status: int = 204, body: bytes | dict[str, t.Any] = b"") -> SafeResponse:
    """Build a SafeResponse."""
    raw = json.dumps(body).encode() if isinstance(body, dict) else body
    target = ResolvedTarget(scheme="https", host="discord.com", port=443, addresses=("1.1.1.1",))
    return SafeResponse(status_code=status, headers=httpx.Headers(), body=raw, truncated=False, target=target)


def embeds(call: t.Any) -> list[dict[str, t.Any]]:
    """Return the embeds of a mocked safe_request call."""
    return t.cast(list[dict[str, t.Any]], json.loads(call.kwargs["content"])["embeds"])


def at(base: datetime, **delta: float) -> datetime:
    """Return ``base`` plus a timedelta."""
    return base + timedelta(**delta)
