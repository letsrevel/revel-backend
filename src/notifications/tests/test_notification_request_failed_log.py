"""A failed notification request logs the context keys, never the context values (#1504)."""

import typing as t
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from accounts.models import RevelUser
from notifications.enums import NotificationType
from notifications.service.signal_handlers import handle_notification_request

pytestmark = pytest.mark.django_db


def test_a_failed_request_logs_only_the_context_keys(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="ctx_user", email="ctx-user@example.com")
    context: dict[str, t.Any] = {"resolve_url": "https://app.example/tickets?search=buyer%40example.com", "n": 1}

    with (
        patch("notifications.service.signal_handlers.create_notification", side_effect=RuntimeError("boom")),
        capture_logs() as logs,
    ):
        handle_notification_request(
            sender=object, user=user, notification_type=next(iter(NotificationType)), context=context
        )

    entry = next(e for e in logs if e["event"] == "notification_request_failed")
    assert "context" not in entry
    assert entry["context_keys"] == ["n", "resolve_url"]
    assert "buyer" not in str(entry)


@pytest.mark.parametrize("context", [None, "not-a-dict"])
def test_a_failed_request_with_an_odd_context_does_not_raise(
    context: t.Any, django_user_model: type[RevelUser]
) -> None:
    user = django_user_model.objects.create_user(username="ctx_odd", email="ctx-odd@example.com")

    with (
        patch("notifications.service.signal_handlers.create_notification", side_effect=RuntimeError("boom")),
        capture_logs() as logs,
    ):
        handle_notification_request(
            sender=object, user=user, notification_type=next(iter(NotificationType)), context=context
        )

    entry = next(e for e in logs if e["event"] == "notification_request_failed")
    assert entry["context_keys"] is None
