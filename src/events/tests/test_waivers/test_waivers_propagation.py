"""Tests for how invitation waivers travel from where they are set to where they are read.

A waiver can be set by an admin (direct invitation), by a token claim, or copied from a pending
invitation when the invited email registers. Each path must keep all six fields. These tests check the
stored rows, and for the readable waivers they check that the user is then allowed.
"""

import json
import typing as t

import pytest
from django.test.client import Client
from django.urls import reverse
from ninja_jwt.tokens import RefreshToken

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Event,
    EventInvitation,
    EventInvitationRequest,
    Organization,
    PendingEventInvitation,
)
from events.service import event_service
from events.service import tokens as token_service
from events.service.event_manager import EligibilityService

from .conftest import (
    ALL_WAIVER_FIELDS,
    READABLE_WAIVERS,
    WaiverScenario,
    WaiverScenarioFactory,
    invite,
    invite_pending,
    make_event,
)

pytestmark = pytest.mark.django_db

all_fields_param = pytest.mark.parametrize("waiver", ALL_WAIVER_FIELDS)
readable_param = pytest.mark.parametrize("waiver", READABLE_WAIVERS)


def _client_for(user: RevelUser) -> Client:
    """Return a test client that sends a JWT for ``user``."""
    refresh = RefreshToken.for_user(user)
    return Client(HTTP_AUTHORIZATION=f"Bearer {str(refresh.access_token)}")  # type: ignore[attr-defined]


@pytest.fixture
def owner_client(organization_owner_user: RevelUser, organization: Organization) -> Client:
    """A client for the organization owner."""
    return _client_for(organization_owner_user)


def _invitee(django_user_model: type[RevelUser], name: str = "invitee") -> RevelUser:
    """Create a user whose email the invitation API accepts (the factory emails use a reserved domain)."""
    return django_user_model.objects.create_user(
        username=name, email=f"{name}@example.com", password="pass", email_verified=True
    )


def _waiver_values(row: EventInvitation | PendingEventInvitation) -> dict[str, bool]:
    """Return the six waiver fields of an invitation row."""
    return {name: getattr(row, name) for name in ALL_WAIVER_FIELDS}


def _only(waiver: str) -> dict[str, bool]:
    """Return the expected waiver values when only ``waiver`` is on."""
    return {name: name == waiver for name in ALL_WAIVER_FIELDS}


def _post_invitation(client: Client, event: Event, email: str, **waivers: bool) -> None:
    """Post a direct invitation through the admin API and assert it worked."""
    url = reverse("api:create_direct_invitations", kwargs={"event_id": event.pk})
    payload = {"emails": [email], **waivers}
    response = client.post(url, data=json.dumps(payload), content_type="application/json")
    assert response.status_code == 200, response.content


def _assert_honoured(scenario: WaiverScenario, user: RevelUser) -> None:
    """Assert that the scenario rule no longer blocks ``user`` on the scenario event."""
    result = EligibilityService(user, scenario.event).check_eligibility()
    if scenario.honoured_reason_code is None:
        assert result.allowed is True, result.reason
    else:
        assert result.allowed is False
        assert result.reason_code == scenario.honoured_reason_code


def _assert_still_blocked(scenario: WaiverScenario, user: RevelUser) -> None:
    """Assert that the scenario rule still blocks ``user`` on the scenario event."""
    result = EligibilityService(user, scenario.event).check_eligibility()
    assert result.allowed is False
    assert result.reason_code == scenario.reason_code


def _claim(client: Client, token_id: str) -> int:
    """Post a token claim through the public API and return the status code."""
    return client.post(reverse("api:event_claim_invitation", kwargs={"token": token_id})).status_code


def _make_token(event: Event, issuer: RevelUser, payload: dict[str, t.Any]) -> str:
    """Create an invitation token with ``payload`` and return its id."""
    token = token_service.create_event_token(
        event=event, issuer=issuer, grants_invitation=True, invitation_payload=payload
    )
    return str(token.pk)


# --- Admin API: direct invitations ---


@all_fields_param
def test_admin_invite_existing_user_persists_waiver(
    owner_client: Client, organization: Organization, django_user_model: type[RevelUser], waiver: str
) -> None:
    """A direct invitation for a registered user stores the posted waiver, and no other."""
    event = make_event(organization, "Admin existing")
    user = _invitee(django_user_model)

    _post_invitation(owner_client, event, user.email, **{waiver: True})

    assert _waiver_values(EventInvitation.objects.get(event=event, user=user)) == _only(waiver)


@all_fields_param
def test_admin_invite_unknown_email_persists_waiver(
    owner_client: Client, organization: Organization, waiver: str
) -> None:
    """A direct invitation for an unknown email stores the posted waiver on the pending row, and no other."""
    event = make_event(organization, "Admin pending")

    _post_invitation(owner_client, event, "unknown-waiver@example.com", **{waiver: True})

    assert not EventInvitation.objects.filter(event=event).exists()
    pending = PendingEventInvitation.objects.get(event=event, email="unknown-waiver@example.com")
    assert _waiver_values(pending) == _only(waiver)


@all_fields_param
def test_admin_reinvite_turns_waiver_off(
    owner_client: Client, organization: Organization, django_user_model: type[RevelUser], waiver: str
) -> None:
    """A second direct invitation with the waiver False turns it off: the admin call is authoritative."""
    event = make_event(organization, "Admin reinvite")
    user = _invitee(django_user_model)
    _post_invitation(owner_client, event, user.email, **{waiver: True})

    _post_invitation(owner_client, event, user.email, **{waiver: False})

    invitation = EventInvitation.objects.get(event=event, user=user)
    assert _waiver_values(invitation) == dict.fromkeys(ALL_WAIVER_FIELDS, False)


# --- Pending invitation becomes a registered invitation ---


@all_fields_param
def test_registration_copies_waiver_from_pending(
    organization: Organization, django_user_model: type[RevelUser], waiver: str
) -> None:
    """When the invited email registers, the invitation gets exactly the waiver of the pending row."""
    event = make_event(organization, "Pending copy")
    invite_pending(event, "newcomer@example.com", **{waiver: True})

    user = django_user_model.objects.create_user(
        username="newcomer@example.com", email="newcomer@example.com", password="pass"
    )

    assert _waiver_values(EventInvitation.objects.get(event=event, user=user)) == _only(waiver)
    assert not PendingEventInvitation.objects.filter(event=event).exists()


@readable_param
def test_registered_pending_invitation_lifts_rule(
    waiver_scenario: WaiverScenarioFactory, django_user_model: type[RevelUser], waiver: str
) -> None:
    """A new user who registers with a pending waiver passes the rule, a new user without one does not."""
    scenario = waiver_scenario(waiver)
    invite_pending(scenario.event, "invited-new@example.com", **{waiver: True})
    invited = django_user_model.objects.create_user(
        username="invited-new@example.com", email="invited-new@example.com", password="pass", email_verified=True
    )
    other = django_user_model.objects.create_user(
        username="other-new@example.com", email="other-new@example.com", password="pass", email_verified=True
    )

    _assert_honoured(scenario, invited)
    _assert_still_blocked(scenario, other)


# --- Token claim through the API ---


@all_fields_param
def test_claim_stores_waiver_from_token(
    organization: Organization,
    organization_owner_user: RevelUser,
    revel_user_factory: RevelUserFactory,
    waiver: str,
) -> None:
    """Claiming a token with one waiver in the payload stores that waiver, and no other."""
    event = make_event(organization, "Claim store")
    user = revel_user_factory()
    token_id = _make_token(event, organization_owner_user, {waiver: True})

    assert _claim(_client_for(user), token_id) == 200

    assert _waiver_values(EventInvitation.objects.get(event=event, user=user)) == _only(waiver)


@readable_param
def test_claimed_waiver_lifts_rule_through_api(
    waiver_scenario: WaiverScenarioFactory,
    organization_owner_user: RevelUser,
    revel_user_factory: RevelUserFactory,
    waiver: str,
) -> None:
    """After a claim, my-status reflects the waiver. A claim of a token without the waiver changes nothing."""
    scenario = waiver_scenario(waiver)
    client = _client_for(scenario.user)
    status_url = reverse("api:get_my_event_status", kwargs={"event_id": scenario.event.pk})
    plain_token = _make_token(scenario.event, organization_owner_user, {})
    assert _claim(client, plain_token) == 200
    _assert_still_blocked(scenario, scenario.user)
    blocked = client.get(status_url).json()
    assert blocked["allowed"] is False
    assert blocked["reason_code"] == scenario.reason_code.value

    assert _claim(client, _make_token(scenario.event, organization_owner_user, {waiver: True})) == 200

    _assert_honoured(scenario, scenario.user)
    honoured = client.get(status_url).json()
    assert honoured["reason_code"] != scenario.reason_code.value
    if scenario.honoured_reason_code is None:
        assert honoured["allowed"] is True


def test_reclaim_of_plain_token_keeps_admin_waiver(
    owner_client: Client,
    organization: Organization,
    organization_owner_user: RevelUser,
    django_user_model: type[RevelUser],
) -> None:
    """A claim of a token that grants no waiver does not turn off a waiver the admin set."""
    event = make_event(organization, "Reclaim keeps")
    user = _invitee(django_user_model)
    _post_invitation(owner_client, event, user.email, waives_questionnaire=True, overrides_max_attendees=True)

    assert _claim(_client_for(user), _make_token(event, organization_owner_user, {})) == 200

    invitation = EventInvitation.objects.get(event=event, user=user)
    assert invitation.waives_questionnaire is True
    assert invitation.overrides_max_attendees is True


# --- Invitation request approval ---


def test_approved_invitation_request_has_no_waivers(
    owner_client: Client, organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    """Approving an invitation request through the admin API creates an invitation with every waiver off."""
    event = make_event(organization, "Approve request", accept_invitation_requests=True)
    user = revel_user_factory()
    request = EventInvitationRequest.objects.create(event=event, user=user)

    url = reverse("api:approve_invitation_request", kwargs={"event_id": event.pk, "request_id": request.pk})
    response = owner_client.post(url)

    assert response.status_code == 204
    invitation = EventInvitation.objects.get(event=event, user=user)
    assert _waiver_values(invitation) == dict.fromkeys(ALL_WAIVER_FIELDS, False)


def test_approve_service_keeps_existing_invitation_waivers(
    organization: Organization,
    organization_owner_user: RevelUser,
    revel_user_factory: RevelUserFactory,
) -> None:
    """Approving a request for a user who holds an invitation does not reset its waivers."""
    event = make_event(organization, "Approve existing", accept_invitation_requests=True)
    user = revel_user_factory()
    invite(event, user, waives_questionnaire=True)
    request = EventInvitationRequest.objects.create(event=event, user=user)

    event_service.approve_invitation_request(request, decided_by=organization_owner_user)

    assert EventInvitation.objects.get(event=event, user=user).waives_questionnaire is True
