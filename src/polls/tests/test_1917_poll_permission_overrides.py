"""``PollPermission`` follows the per-event staff override (#1917)."""

import typing as t

import pytest
from django.test.client import Client
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from events.models.event import Event
from events.models.mixins import ResourceVisibility
from events.models.organization import Organization, OrganizationStaff, PermissionMap, PermissionsSchema
from polls.models import Poll
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db


def _client(organization: Organization, user: RevelUser, event: Event, default: bool, override: bool) -> Client:
    schema = PermissionsSchema(
        default=PermissionMap(manage_polls=default),
        event_overrides={event.id: PermissionMap(manage_polls=override)},
    )
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=schema.model_dump(mode="json"))
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


def _patch(client: Client, poll: Poll) -> int:
    return int(
        client.patch(f"/api/polls/{poll.id}/", data={"name": "Renamed"}, content_type="application/json").status_code
    )


@pytest.fixture
def poll(organization: Organization, event: Event, questionnaire: Questionnaire) -> Poll:
    return Poll.objects.create(
        organization=organization,
        event=event,
        questionnaire=questionnaire,
        vote_visibility=ResourceVisibility.PUBLIC,
        status=Poll.PollStatus.DRAFT,
    )


def test_override_grants_when_default_off(
    organization: Organization, revel_user_factory: t.Any, event: Event, poll: Poll
) -> None:
    client = _client(organization, revel_user_factory(), event, default=False, override=True)
    assert _patch(client, poll) == 200


def test_override_revokes_when_default_on(
    organization: Organization, revel_user_factory: t.Any, event: Event, poll: Poll
) -> None:
    client = _client(organization, revel_user_factory(), event, default=True, override=False)
    assert _patch(client, poll) == 403


def test_poll_without_event_uses_the_default_map(
    organization: Organization, revel_user_factory: t.Any, event: Event, questionnaire: Questionnaire
) -> None:
    client = _client(organization, revel_user_factory(), event, default=True, override=False)
    eventless = Poll.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        vote_visibility=ResourceVisibility.PUBLIC,
        status=Poll.PollStatus.DRAFT,
    )
    assert _patch(client, eventless) == 200
