"""Fixtures for the #1834 auto-join tests (this package only)."""

import typing as t
from unittest import mock

import pytest

from events.models import (
    Organization,
)
from events.tests.test_service.test_auto_join_1834.helpers import Sent
from notifications.signals import notification_requested


@pytest.fixture
def sent() -> t.Iterator[list[Sent]]:
    calls: list[Sent] = []
    with mock.patch.object(
        notification_requested,
        "send",
        side_effect=lambda *a, **kw: calls.append(Sent(kw["notification_type"], kw["user"], kw.get("context", {}))),
    ):
        yield calls


@pytest.fixture
def org(organization: Organization) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


@pytest.fixture
def webhooks_on(settings: t.Any) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
