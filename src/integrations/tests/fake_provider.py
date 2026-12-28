"""In-memory ``ListingProvider`` used by every non-translator test."""

import re
import typing as t
from urllib.parse import urlencode

from django.http import HttpRequest

from integrations.enums import IntegrationErrorCode
from integrations.exceptions import ProviderError
from integrations.providers.base import (
    NotificationKind,
    RemoteAccount,
    RemoteEvent,
    RemoteEventRef,
    RemoteEventSummary,
    RemoteTicketClass,
    ResolvedNotification,
    TokenSet,
    WebhookNotification,
)

_EVENT_PATH = re.compile(r"^/events/([^/]+)/")
_ORDER_PATH = re.compile(r"^/orders/([^/]+)/$")
_KIND_BY_ACTION: dict[str, NotificationKind] = {
    "order.placed": "order_changed",
    "order.refunded": "order_changed",
    "order.updated": "order_changed",
    "attendee.updated": "order_changed",
    "event.published": "event_published",
    "event.unpublished": "event_unpublished",
}


class FakeProvider:
    key: t.ClassVar[str] = "fake"
    display_name: t.ClassVar[str] = "Fake"

    def __init__(self, accounts: list[RemoteAccount] | None = None) -> None:
        self.accounts = accounts or [RemoteAccount(remote_id="acc-1", name="Fake Org")]
        self.exchanged: list[str] = []
        self.revoked: list[str] = []
        self.webhooks: dict[str, str] = {}  # remote webhook id -> url
        self.fail_exchange: ProviderError | None = None
        self.fail_webhook: ProviderError | None = None
        self._counter = 0
        self.events: dict[str, RemoteEvent] = {}
        self.calls: list[tuple[str, ...]] = []
        self.fail: dict[str, ProviderError] = {}
        self.fail_once: dict[str, ProviderError] = {}
        self.missing: set[str] = set()
        self._event_counter = 0
        self._tc_counter = 0
        self.orders: dict[str, str] = {}  # order id -> event id
        # Long-form body kept apart from `description_html`, mirroring platforms (Eventbrite)
        # where the listing read leaves the legacy field null and the body lives elsewhere.
        self.descriptions: dict[str, str] = {}
        self.budget: int | None = None

    def authorize_url(self, state: str, redirect_uri: str) -> str:
        return "https://fake.example/authorize?" + urlencode({"state": state, "redirect_uri": redirect_uri})

    def exchange_code(self, code: str, redirect_uri: str) -> TokenSet:
        if self.fail_exchange:
            raise self.fail_exchange
        self.exchanged.append(code)
        return TokenSet(access_token=f"tok-{code}")

    def revoke(self, token: TokenSet) -> None:
        self.revoked.append(token.access_token)

    def list_accounts(self, token: TokenSet) -> list[RemoteAccount]:
        if token.access_token == "tok-revoked":
            raise ProviderError(IntegrationErrorCode.CONNECTION_REVOKED, "401")
        return list(self.accounts)

    def register_webhook(self, token: TokenSet, account_id: str, url: str) -> str:
        if self.fail_webhook:
            raise self.fail_webhook
        self._counter += 1
        wid = f"wh-{self._counter}"
        self.webhooks[wid] = url
        return wid

    def unregister_webhook(self, token: TokenSet, remote_webhook_id: str) -> None:
        self.webhooks.pop(remote_webhook_id, None)

    def parse_webhook(self, request: HttpRequest) -> WebhookNotification:
        import json

        body: dict[str, t.Any] = json.loads(request.body or b"{}")
        if "action" not in body or "path" not in body:
            raise ProviderError(IntegrationErrorCode.PROVIDER_REJECTED, "malformed")
        return WebhookNotification(action=body["action"], resource_path=body["path"], raw=body)

    def resolve_notification(self, token: TokenSet, notification: WebhookNotification) -> ResolvedNotification:
        """Map the action to a kind and find the event id; ``raw["kind"]`` lets tests force a kind."""
        self._guard("resolve_notification", notification.resource_path)
        raw_kind = notification.raw.get("kind")
        kind = t.cast(NotificationKind, raw_kind) if raw_kind else _KIND_BY_ACTION.get(notification.action, "ignored")
        if kind == "ignored":
            return ResolvedNotification(remote_event_id=None, kind="ignored")
        if match := _EVENT_PATH.match(notification.resource_path):
            return ResolvedNotification(remote_event_id=match.group(1), kind=kind)
        if match := _ORDER_PATH.match(notification.resource_path):
            event_id = self.orders.get(match.group(1))
            if event_id is None:
                return ResolvedNotification(remote_event_id=None, kind="ignored")
            return ResolvedNotification(remote_event_id=event_id, kind=kind)
        return ResolvedNotification(remote_event_id=None, kind="ignored")

    def resolves_remotely(self, notification: WebhookNotification) -> bool:
        """Mirror the real provider: only an order path costs a fetch."""
        kind = notification.raw.get("kind") or _KIND_BY_ACTION.get(notification.action, "ignored")
        return (
            kind != "ignored"
            and not _EVENT_PATH.match(notification.resource_path)
            and bool(_ORDER_PATH.match(notification.resource_path))
        )

    def remaining_budget(self) -> int | None:
        """Return the configured budget (None = unknown)."""
        return self.budget

    def _guard(self, method: str, *ids: str) -> None:
        """Record method call and check for configured failures (``fail_once`` fires only once)."""
        self.calls.append((method, *ids))
        if method in self.fail_once:
            raise self.fail_once.pop(method)
        if method in self.fail:
            raise self.fail[method]

    def _stored(self, remote_id: str) -> RemoteEvent:
        """Retrieve a stored event or raise REMOTE_EVENT_MISSING."""
        if remote_id in self.missing or remote_id not in self.events:
            raise ProviderError(IntegrationErrorCode.REMOTE_EVENT_MISSING, "not found")
        return self.events[remote_id]

    # -- read -----------------------------------------------------------------
    def list_events(self, token: TokenSet, account_id: str) -> list[RemoteEventSummary]:
        """List remote events in an account."""
        self._guard("list_events", account_id)
        return [
            RemoteEventSummary(remote_id=rid, name=e.name, start=e.start, status=e.status, url=e.url)
            for rid, e in self.events.items()
        ]

    def get_event(self, token: TokenSet, remote_id: str) -> RemoteEvent:
        """Fetch a remote event including ticket classes and venue."""
        self._guard("get_event", remote_id)
        return self._stored(remote_id).model_copy(deep=True)

    # -- write ----------------------------------------------------------------
    def create_event(self, token: TokenSet, account_id: str, event: RemoteEvent) -> RemoteEventRef:
        """Create a remote event."""
        self._guard("create_event", account_id)
        self._event_counter += 1
        rid = f"ev-{self._event_counter}"
        url = f"https://fake.example/e/{rid}"
        self.events[rid] = event.model_copy(
            deep=True,
            update={
                "remote_id": rid,
                "account_id": account_id,
                "status": "draft",
                "url": url,
                "ticket_classes": [],
            },
        )
        return RemoteEventRef(remote_id=rid, url=url, status="draft")

    def update_event(self, token: TokenSet, remote_id: str, event: RemoteEvent) -> RemoteEventRef:
        """Update a remote event."""
        self._guard("update_event", remote_id)
        current = self._stored(remote_id)
        self.events[remote_id] = event.model_copy(
            deep=True,
            update={
                "remote_id": remote_id,
                "account_id": current.account_id,
                "status": current.status,
                "url": current.url,
                "ticket_classes": current.ticket_classes,
                "currency": event.currency or current.currency,
            },
        )
        return RemoteEventRef(remote_id=remote_id, url=current.url, status=current.status)

    def get_description(self, token: TokenSet, remote_id: str) -> str:
        """Long-form description HTML, for imports; falls back to the inline field."""
        self._guard("get_description", remote_id)
        return self.descriptions.get(remote_id, self._stored(remote_id).description_html)

    def set_description(self, token: TokenSet, remote_id: str, html: str) -> None:
        """Set long-form description (structured content on some platforms)."""
        self._guard("set_description", remote_id)
        self._stored(remote_id).description_html = html

    def publish_event(self, token: TokenSet, remote_id: str) -> None:
        """Publish a remote event."""
        self._guard("publish_event", remote_id)
        self._stored(remote_id).status = "live"

    def cancel_event(self, token: TokenSet, remote_id: str) -> None:
        """Cancel a remote event."""
        self._guard("cancel_event", remote_id)
        self._stored(remote_id).status = "cancelled"

    def upsert_ticket_class(self, token: TokenSet, remote_event_id: str, tc: RemoteTicketClass) -> str:
        """Create or update a ticket class, returning its remote ID."""
        self._guard("upsert_ticket_class", remote_event_id, tc.remote_id or "")
        event = self._stored(remote_event_id)
        if tc.remote_id is None:
            self._tc_counter += 1
            stored = tc.model_copy(update={"remote_id": f"tc-{self._tc_counter}"})
            event.ticket_classes.append(stored)
        else:
            if tc.remote_id not in {c.remote_id for c in event.ticket_classes}:
                raise ProviderError(IntegrationErrorCode.REMOTE_EVENT_MISSING, "ticket class not found")
            stored = tc.model_copy(deep=True)
            event.ticket_classes = [stored if c.remote_id == tc.remote_id else c for c in event.ticket_classes]
        return t.cast(str, stored.remote_id)

    def delete_ticket_class(self, token: TokenSet, remote_event_id: str, remote_id: str) -> None:
        """Delete a ticket class."""
        self._guard("delete_ticket_class", remote_event_id, remote_id)
        event = self._stored(remote_event_id)
        event.ticket_classes = [c for c in event.ticket_classes if c.remote_id != remote_id]

    def set_ticket_class_paused(self, token: TokenSet, remote_event_id: str, remote_id: str, paused: bool) -> None:
        """Pause (hide) or unpause a ticket class."""
        self._guard("set_ticket_class_paused", remote_event_id, remote_id)
        for c in self._stored(remote_event_id).ticket_classes:
            if c.remote_id == remote_id:
                c.hidden = paused
