"""Writers of notification rows lock them in one order, and a dispatch tolerates a deleted row."""

import typing as t
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from notifications.enums import NotificationType
from notifications.models import Notification, NotificationDelivery
from notifications.service.templates import registry
from notifications.tasks import dispatch_notification

pytestmark = pytest.mark.django_db


def _notification(user: RevelUser) -> Notification:
    return Notification.objects.create(
        user=user, notification_type=NotificationType.ORG_CONTACT_MESSAGE_RECEIVED, context={"message_id": "x"}
    )


def test_mark_all_read_locks_the_rows_in_pk_order(regular_user: RevelUser, member_user: RevelUser) -> None:
    mine = [_notification(regular_user) for _ in range(3)]
    other = _notification(member_user)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(regular_user).access_token}")  # type: ignore[attr-defined]

    with CaptureQueriesContext(connection) as queries:
        response = client.post("/api/notifications/mark-all-read")

    assert response.status_code == 200, response.content
    assert not Notification.objects.filter(pk__in=[n.pk for n in mine], read_at__isnull=True).exists()
    other.refresh_from_db()
    assert other.read_at is None
    (lock,) = [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
    assert 'FROM "notifications_notification"' in lock and "ORDER BY 1 ASC" in lock


def test_a_dispatch_of_a_row_that_is_deleted_meanwhile_ends_quietly(regular_user: RevelUser) -> None:
    notification = _notification(regular_user)
    real = registry.get_template

    def delete_first(notification_type: str) -> t.Any:
        Notification.objects.filter(pk=notification.pk).delete()
        return real(notification_type)

    with patch.object(registry, "get_template", delete_first), patch("notifications.tasks.logger") as log:
        result = dispatch_notification(str(notification.pk))

    assert result["deliveries_created"] == 0
    log.exception.assert_not_called()
    assert not NotificationDelivery.objects.exists()
