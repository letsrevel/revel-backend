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


def _client(organization: Organization, user: RevelUser, event: Event, default: bool, override: bool | None) -> Client:
    """``override=None``: the event override names only another right."""
    schema = PermissionsSchema(
        default=PermissionMap(manage_polls=default),
        event_overrides={
            event.id: {"view_organization_details": True} if override is None else {"manage_polls": override}
        },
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


@pytest.mark.parametrize("default", [True, False])
def test_a_right_left_out_of_the_override_follows_the_default(
    organization: Organization, revel_user_factory: t.Any, event: Event, poll: Poll, default: bool
) -> None:
    client = _client(organization, revel_user_factory(), event, default=default, override=None)
    assert (_patch(client, poll) == 200) is default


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


# --- The target event of a create or an event change decides too ---------------------------------------


def _two_event_client(
    organization: Organization, user: RevelUser, allowed: Event, denied: Event, default: bool
) -> Client:
    """Staff with ``manage_polls`` granted on ``allowed`` and revoked on ``denied`` by override."""
    schema = PermissionsSchema(
        default=PermissionMap(manage_polls=default),
        event_overrides={
            allowed.id: {"manage_polls": True},
            denied.id: {"manage_polls": False},
        },
    )
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=schema.model_dump(mode="json"))
    return Client(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")  # type: ignore[attr-defined]


@pytest.fixture
def other_event(organization: Organization, event: Event) -> Event:
    """A second event of the same organization."""
    return Event.objects.create(
        organization=organization,
        name="Other Polls Event",
        slug="other-polls-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        start=event.start,
    )


def _move(client: Client, poll: Poll, event_id: t.Any) -> int:
    data = {"event_id": str(event_id) if event_id else None}
    return int(client.patch(f"/api/polls/{poll.id}/", data=data, content_type="application/json").status_code)


def _create(client: Client, organization: Organization, event: Event) -> int:
    payload = {
        "name": "p",
        "event_id": str(event.id),
        "vote_visibility": "public",
        "result_visibility": "public",
        "result_timing": "after_vote",
        "staff_anonymous": True,
        "public_anonymous": True,
    }
    response = client.post(f"/api/polls/organizations/{organization.id}", data=payload, content_type="application/json")
    return int(response.status_code)


def test_event_change_needs_the_permission_on_the_target_event(
    organization: Organization, revel_user_factory: t.Any, event: Event, other_event: Event, poll: Poll
) -> None:
    client = _two_event_client(organization, revel_user_factory(), allowed=event, denied=other_event, default=False)
    assert _patch(client, poll) == 200  # the override on the poll's event lets the staff member edit it
    assert _move(client, poll, other_event.id) == 403
    poll.refresh_from_db()
    assert poll.event_id == event.id


def test_event_change_to_an_allowed_event_succeeds(
    organization: Organization,
    revel_user_factory: t.Any,
    event: Event,
    other_event: Event,
    questionnaire: Questionnaire,
) -> None:
    client = _two_event_client(organization, revel_user_factory(), allowed=other_event, denied=event, default=True)
    eventless = Poll.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        vote_visibility=ResourceVisibility.PUBLIC,
        status=Poll.PollStatus.DRAFT,
    )
    assert _move(client, eventless, other_event.id) == 200
    assert _move(client, Poll.objects.get(pk=eventless.pk), event.id) == 403


def test_detach_to_the_organization_uses_the_default_map(
    organization: Organization, revel_user_factory: t.Any, event: Event, other_event: Event, poll: Poll
) -> None:
    client = _two_event_client(organization, revel_user_factory(), allowed=event, denied=other_event, default=False)
    assert _patch(client, poll) == 200
    assert _move(client, poll, None) == 403
    poll.refresh_from_db()
    assert poll.event_id == event.id


def test_create_on_an_event_needs_the_permission_on_that_event(
    organization: Organization, revel_user_factory: t.Any, event: Event, other_event: Event
) -> None:
    client = _two_event_client(organization, revel_user_factory(), allowed=event, denied=other_event, default=True)
    assert _create(client, organization, event) == 201
    assert _create(client, organization, other_event) == 403
    assert not Poll.objects.filter(event=other_event).exists()
