"""The ``integrations.disconnect_after_ownership_transfer`` task (ownership transfer cleanup, #1668)."""

import typing as t
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization, OrganizationOwnershipTransfer
from events.tests.test_ownership_transfer.flow_helpers import Status, make_transfer
from integrations.models import PlatformConnection
from integrations.tasks import disconnect_after_ownership_transfer
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db


def _completed(org: Organization, **fields: t.Any) -> OrganizationOwnershipTransfer:
    fields.setdefault("disconnect_integrations", True)
    fields.setdefault("completed_at", timezone.now() - timedelta(minutes=10))
    return make_transfer(org, Status.COMPLETED, **fields)


def _connect(org: Organization, provider: str = "fake", **fields: t.Any) -> PlatformConnection:
    fields.setdefault("access_token", f"tok-{provider}")
    return PlatformConnection.objects.create(organization=org, provider=provider, **fields)


def test_deletes_connections_revokes_remote_and_stamps(organization: Organization, fake_provider: FakeProvider) -> None:
    conn = _connect(organization, webhook_remote_id="wh-9")
    fake_provider.webhooks["wh-9"] = "https://x"
    transfer = _completed(organization)

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert not PlatformConnection.objects.filter(organization=organization).exists()
    assert fake_provider.webhooks == {}
    assert fake_provider.revoked == [conn.token().access_token]
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is not None


def test_provider_missing_from_registry_still_deletes_and_stamps(organization: Organization) -> None:
    _connect(organization, "removed-provider")
    transfer = _completed(organization)

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert not PlatformConnection.objects.filter(organization=organization).exists()
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is not None


def test_remote_revoke_failure_does_not_stop_delete_and_stamp(
    organization: Organization, fake_provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(organization)
    _connect(organization, "removed-provider")
    transfer = _completed(organization)

    def boom(token: t.Any) -> None:
        raise RuntimeError("remote is down")

    monkeypatch.setattr(fake_provider, "revoke", boom)

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert not PlatformConnection.objects.filter(organization=organization).exists()
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is not None


def test_unreadable_stored_token_still_deletes_and_stamps(
    organization: Organization, fake_provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token that cannot be read (for example after a key change) skips only that connection's remote revoke."""
    good = _connect(organization)
    _connect(organization, "broken", access_token="tok-broken")
    transfer = _completed(organization)
    readable = PlatformConnection.token

    def token(self: PlatformConnection) -> t.Any:
        if self.provider == "broken":
            raise ValueError("cannot decrypt")
        return readable(self)

    monkeypatch.setattr(PlatformConnection, "token", token)

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert not PlatformConnection.objects.filter(organization=organization).exists()
    assert fake_provider.revoked == [good.access_token]
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is not None


def test_second_run_does_not_delete_a_connection_made_after_the_stamp(
    organization: Organization, fake_provider: FakeProvider
) -> None:
    _connect(organization)
    transfer = _completed(organization)
    disconnect_after_ownership_transfer(str(transfer.pk))
    new = _connect(organization, access_token="new-owner-token")

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert PlatformConnection.objects.filter(pk=new.pk).exists()
    assert fake_provider.revoked == ["tok-fake"]


def test_other_organization_is_left_alone(
    organization: Organization, django_user_model: type[RevelUser], fake_provider: FakeProvider
) -> None:
    other_owner = django_user_model.objects.create_user(
        username="dc_other", email="dc_other@example.com", password="pw"
    )
    other = Organization.objects.create(name="Other", slug="dc-other", owner=other_owner)
    keep = _connect(other)
    transfer = _completed(organization)

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert PlatformConnection.objects.filter(pk=keep.pk).exists()


@pytest.mark.parametrize(
    "fields",
    [{"status": Status.ACCEPTED}, {"disconnect_integrations": False}],
    ids=["not-completed", "disconnect-not-asked"],
)
def test_does_nothing_unless_completed_and_asked(
    organization: Organization, fake_provider: FakeProvider, fields: dict[str, t.Any]
) -> None:
    conn = _connect(organization)
    status = fields.pop("status", Status.COMPLETED)
    transfer = make_transfer(organization, status, **{"disconnect_integrations": True, **fields})

    disconnect_after_ownership_transfer(str(transfer.pk))

    assert PlatformConnection.objects.filter(pk=conn.pk).exists()
    transfer.refresh_from_db()
    assert transfer.integrations_disconnected_at is None


def test_missing_transfer_returns_quietly() -> None:
    assert disconnect_after_ownership_transfer(str(uuid.uuid4())) is None
