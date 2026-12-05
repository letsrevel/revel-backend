"""Connecting is refused while an ownership transfer cleanup is pending (#1668)."""

import typing as t
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Organization
from events.tests.test_ownership_transfer.flow_helpers import Status, make_transfer
from integrations.enums import IntegrationErrorCode
from integrations.exceptions import IntegrationError
from integrations.models import PlatformConnection
from integrations.service import connection_service
from integrations.service import state as state_service
from integrations.tasks import disconnect_after_ownership_transfer
from integrations.tests.fake_provider import FakeProvider

pytestmark = pytest.mark.django_db


def _pending(org: Organization, **fields: t.Any) -> t.Any:
    return make_transfer(
        org,
        Status.COMPLETED,
        disconnect_integrations=True,
        completed_at=timezone.now() - timedelta(minutes=1),
        **fields,
    )


def test_complete_connect_refused_until_cleanup_is_stamped(
    organization: Organization, organization_owner_user: RevelUser, fake_provider: FakeProvider
) -> None:
    transfer = _pending(organization)
    state = state_service.mint_state(
        organization_id=organization.id, user_id=organization_owner_user.id, provider="fake"
    )

    with pytest.raises(IntegrationError) as exc:
        connection_service.complete_connect(state, code="g1")
    assert exc.value.code == IntegrationErrorCode.OWNERSHIP_CHANGE_PENDING
    assert not PlatformConnection.objects.exists()

    disconnect_after_ownership_transfer(str(transfer.pk))
    conn = connection_service.complete_connect(state, code="g2")
    assert conn.status == PlatformConnection.Status.ACTIVE


def test_begin_connect_refused_while_cleanup_is_pending(
    organization: Organization, organization_owner_user: RevelUser, fake_provider: FakeProvider
) -> None:
    transfer = _pending(organization)

    with pytest.raises(IntegrationError) as exc:
        connection_service.begin_connect(organization, organization_owner_user, "fake")
    assert exc.value.code == IntegrationErrorCode.OWNERSHIP_CHANGE_PENDING

    disconnect_after_ownership_transfer(str(transfer.pk))
    assert connection_service.begin_connect(organization, organization_owner_user, "fake").state


def test_transfer_without_disconnect_does_not_block(
    organization: Organization, organization_owner_user: RevelUser, fake_provider: FakeProvider
) -> None:
    make_transfer(organization, Status.COMPLETED, disconnect_integrations=False, completed_at=timezone.now())
    assert connection_service.begin_connect(organization, organization_owner_user, "fake").state
