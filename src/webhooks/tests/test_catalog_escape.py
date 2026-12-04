"""User text in chat renderers is escaped per provider format (#1693)."""

import json
import typing as t
import uuid

from webhooks import catalog_operator, catalog_org
from webhooks.catalog import get_spec
from webhooks.models import Destination
from webhooks.providers.slack import SlackProvider
from webhooks.types import Envelope, RenderedItem

HOSTILE = "[click](https://evil.example) **x** _y_"
SLACK_ESCAPED = "[click](https://evil.example) *\u200b*\u200bx*\u200b*\u200b _\u200by_\u200b"
DISCORD = Destination.Provider.DISCORD
SLACK = Destination.Provider.SLACK
PUSHOVER = Destination.Provider.PUSHOVER
URL = "https://hooks.slack.com/services/T0001/B0002/SECRETtoken1234"
DASH = "https://app.example/dash"


def _render(type: str, provider: str, data: dict[str, t.Any]) -> RenderedItem:
    envelope = t.cast(Envelope, {"id": "x", "type": type, "data": {"dashboard_url": DASH, **data}})
    return get_spec(type).renderers[provider](envelope)


def _text(item: RenderedItem) -> str:
    return "\n".join([item.title, item.description, *(f"{k}{v}" for k, v in item.fields)])


def _slack_text(item: RenderedItem) -> str:
    (req,) = SlackProvider().build_requests({"url": URL}, [(uuid.uuid4(), item)])
    body = json.loads(req.body)
    return "\n".join(
        b["text"]["text"] for b in body["blocks"] if b["type"] == "section" and "Open>" not in b["text"]["text"]
    )


TICKET_SOLD = {
    "event": {"id": "e", "name": HOSTILE, "slug": "e"},
    "lines": [{"tier": HOSTILE, "quantity": 1, "amount": "5"}],
    "quantity": 1,
    "total": "5",
    "currency": "EUR",
    "source": "online",
    "attendee_name": HOSTILE,
}
SUMMARY = {
    "cadence": "weekly",
    "period_start": "2026-12-01T00:00:00+00:00",
    "period_end": "2026-12-08T00:00:00+00:00",
    "timezone": "UTC",
    "tickets_sold": 0,
    "gross": [],
    "refunds": 0,
    "refunded": [],
    "rsvps_yes": 0,
    "rsvps_no": 0,
    "rsvps_maybe": 0,
    "membership_requests": 0,
    "pending_evaluations": 0,
    "upcoming": [{"name": HOSTILE, "starts_at": "2026-12-02T10:00:00+00:00", "attending": 1, "capacity": None}],
}
ORG_CREATED = {"organization_id": "o", "name": HOSTILE, "owner_email": None, "organization_count": 2}
CASES: list[tuple[str, dict[str, t.Any]]] = [
    (catalog_org.TICKET_SOLD, TICKET_SOLD),
    (catalog_org.ORGANIZATION_SUMMARY, SUMMARY),
    (catalog_operator.ORGANIZATION_CREATED, ORG_CREATED),
]


def test_discord_escapes_markdown() -> None:
    for type, data in CASES:
        text = _text(_render(type, DISCORD, data))
        assert "[click](" not in text
        assert "\\[click\\]\\(https\\://evil.example\\)" in text
        assert "\\*\\*x\\*\\*" in text


def test_discord_keeps_own_bold() -> None:
    text = _text(_render(catalog_org.TICKET_SOLD, DISCORD, TICKET_SOLD))
    escaped = "\\[click\\]\\(https\\://evil.example\\) \\*\\*x\\*\\* \\_y\\_"
    assert text.startswith(f"Tickets sold\n🎟️ 1 ticket sold for **{escaped}** (1× ")


def test_slack_neutralises_markdown() -> None:
    for type, data in CASES:
        text = _slack_text(_render(type, SLACK, data))
        assert "<https://evil" not in text
        assert "*x*" not in text
        assert "_y_" not in text
        assert SLACK_ESCAPED in text


def test_pushover_keeps_raw_text() -> None:
    for type, data in CASES:
        assert HOSTILE in _text(_render(type, PUSHOVER, data))
