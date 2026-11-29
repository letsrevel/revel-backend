"""An unhandled 500 saves nothing of the request: no write and no ``on_commit`` callback (#1627).

Ninja handles the exception inside the view, so the ``ATOMIC_REQUESTS`` block sees a normal return. Without the
rollback mark of the general handler, it commits the writes that the request made before the failure, and runs the
request's ``on_commit`` callbacks. A handler that an app maps to a status keeps committing (see the VIES 503 tests).
"""

import typing as t
from unittest.mock import Mock, patch

import orjson
import pytest
from django.db import transaction
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models import TicketTier

pytestmark = pytest.mark.django_db


def test_an_unhandled_error_drops_the_earlier_write_and_the_callback(
    event_ticket_tier: TicketTier,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The request block is a savepoint of the test transaction: its rollback drops the write and the callback."""
    tier = event_ticket_tier
    client = Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(organization_owner_user).access_token}")  # type: ignore[attr-defined]
    url = reverse("api:update_ticket_tier", kwargs={"event_id": tier.event_id, "tier_id": tier.id})
    after_commit = Mock()

    def write_then_fail(target: TicketTier, payload: t.Any) -> TicketTier:
        TicketTier.objects.filter(pk=target.pk).update(name="Written before the failure")
        transaction.on_commit(after_commit)
        raise RuntimeError("a bug after a write")

    with (
        patch("events.service.ticket_service.update_ticket_tier", side_effect=write_then_fail),
        django_capture_on_commit_callbacks(execute=True) as callbacks,
    ):
        response = client.put(url, data=orjson.dumps({"name": "x"}), content_type="application/json")

    assert response.status_code == 500, response.content
    assert TicketTier.objects.get(pk=tier.pk).name == tier.name
    assert callbacks == []
    after_commit.assert_not_called()
