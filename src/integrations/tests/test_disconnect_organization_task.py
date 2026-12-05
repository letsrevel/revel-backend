"""The ``integrations.disconnect_organization`` task (ownership transfer cleanup, #1668)."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models import RevelUser
from events.models import Organization
from integrations.models import PlatformConnection
from integrations.tasks import disconnect_organization

pytestmark = pytest.mark.django_db

DISCONNECT = "integrations.service.connection_service.disconnect"


def test_disconnects_each_provider_of_the_organization(organization: Organization) -> None:
    PlatformConnection.objects.create(organization=organization, provider="eventbrite", access_token="a")
    PlatformConnection.objects.create(organization=organization, provider="fake", access_token="b")

    with patch(DISCONNECT) as disconnect:
        disconnect_organization(str(organization.pk))

    assert disconnect.call_count == 2
    assert {call.args for call in disconnect.call_args_list} == {(organization, "eventbrite"), (organization, "fake")}


def test_other_organization_connection_is_left_alone(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    other_owner = django_user_model.objects.create_user(
        username="dc_other", email="dc_other@example.com", password="pw"
    )
    other = Organization.objects.create(name="Other", slug="dc-other", owner=other_owner)
    PlatformConnection.objects.create(organization=organization, provider="eventbrite", access_token="a")
    PlatformConnection.objects.create(organization=other, provider="fake", access_token="b")

    with patch(DISCONNECT) as disconnect:
        disconnect_organization(str(organization.pk))

    disconnect.assert_called_once_with(organization, "eventbrite")


def test_organization_without_connections_calls_nothing(organization: Organization) -> None:
    with patch(DISCONNECT) as disconnect:
        disconnect_organization(str(organization.pk))
    disconnect.assert_not_called()


def test_missing_organization_returns_without_calling(caplog: pytest.LogCaptureFixture) -> None:
    with patch(DISCONNECT) as disconnect:
        assert disconnect_organization(str(uuid.uuid4())) is None
    disconnect.assert_not_called()
