"""Lost-dispatch safety net: the beat sweep re-sends the integrations cleanup (#1668)."""

import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer
from events.service.organization_service import ownership_transfer_flow as flow
from events.tests.test_ownership_transfer.flow_helpers import (
    Status,
    make_org,
    make_transfer,
    make_user,
)
from integrations import registry
from integrations.models import PlatformConnection
from integrations.tasks import disconnect_after_ownership_transfer
from integrations.tests.fake_provider import FakeProvider

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("flag_on")]

SEND_TASK = "events.service.organization_service.ownership_transfer.current_app"


@pytest.fixture
def flag_on() -> t.Iterator[None]:
    with override_settings(FEATURE_ORGANIZATION_TRANSFER=True):
        yield


@pytest.fixture
def fake_provider(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    provider = FakeProvider()
    monkeypatch.setattr(registry, "PROVIDERS", {"fake": provider})
    return provider


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_owner")


@pytest.fixture
def recipient(django_user_model: type[RevelUser]) -> RevelUser:
    return make_user(django_user_model, "tr_recipient")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return make_org(owner)


def _completed(org: Organization, age: timedelta, **fields: t.Any) -> OrganizationOwnershipTransfer:
    return make_transfer(
        org, Status.COMPLETED, disconnect_integrations=True, completed_at=timezone.now() - age, **fields
    )


def _run_task_inline(name: str, args: list[str]) -> None:
    assert name == "integrations.disconnect_after_ownership_transfer"
    disconnect_after_ownership_transfer(*args)


def test_lost_dispatch_is_recovered_by_the_sweep(
    org: Organization,
    recipient: RevelUser,
    fake_provider: FakeProvider,
) -> None:
    PlatformConnection.objects.create(organization=org, provider="fake", access_token="tok")
    transfer = make_transfer(
        org,
        Status.ACCEPTED,
        recipient_email=recipient.email,
        to_user=recipient,
        disconnect_integrations=True,
        completes_at=timezone.now() - timedelta(minutes=1),
    )
    # The completion commits but its on_commit callbacks never run: the dispatch is lost.
    with patch(SEND_TASK) as lost, patch("events.tasks.ownership_transfer.send_ownership_transfer_notice.delay"):
        assert flow.complete_due_transfers() == 1
    lost.send_task.assert_not_called()
    assert PlatformConnection.objects.filter(organization=org).exists()
    transfer.refresh_from_db()
    OrganizationOwnershipTransfer.objects.filter(pk=transfer.pk).update(
        completed_at=timezone.now() - timedelta(minutes=6)
    )

    with patch(SEND_TASK) as celery_app:
        celery_app.send_task.side_effect = _run_task_inline
        flow.complete_due_transfers()

    assert not PlatformConnection.objects.filter(organization=org).exists()
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is not None


def test_sweep_ignores_stamped_recent_and_not_asked_transfers(org: Organization) -> None:
    _completed(org, timedelta(minutes=30), integrations_disconnected_at=timezone.now())
    _completed(org, timedelta(minutes=1))
    not_asked = _completed(org, timedelta(minutes=30))
    OrganizationOwnershipTransfer.objects.filter(pk=not_asked.pk).update(disconnect_integrations=False)

    with patch(SEND_TASK) as celery_app:
        flow.complete_due_transfers()

    celery_app.send_task.assert_not_called()


def test_sweep_sends_the_task_for_an_old_unstamped_transfer(org: Organization) -> None:
    transfer = _completed(org, timedelta(minutes=6))

    with patch(SEND_TASK) as celery_app:
        flow.complete_due_transfers()

    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )


@override_settings(FEATURE_ORGANIZATION_TRANSFER=False)
def test_sweep_runs_with_the_flag_off_for_admin_transfers(org: Organization) -> None:
    """The admin transfer is not behind the flag, so its cleanup recovery must not be either."""
    transfer = _completed(org, timedelta(minutes=6))

    with patch(SEND_TASK) as celery_app:
        assert flow.complete_due_transfers() == 0

    celery_app.send_task.assert_called_once_with(
        "integrations.disconnect_after_ownership_transfer", args=[str(transfer.pk)]
    )
