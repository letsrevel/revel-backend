"""Lowering an organization's visibility below what its live events need is refused (#1882)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from events.models import Event, Organization

pytestmark = pytest.mark.django_db


def _set_org(organization: Organization, visibility: str) -> None:
    Organization.objects.filter(pk=organization.pk).update(visibility=visibility)


def _org_visibility(organization: Organization) -> str:
    organization.refresh_from_db()
    return str(organization.visibility)


def _event(
    organization: Organization, *, status: str = "open", visibility: str = "public", ended: bool = False
) -> Event:
    now = timezone.now()
    start, end = (
        (now - timedelta(days=2), now - timedelta(days=1))
        if ended
        else (now + timedelta(days=1), now + timedelta(days=2))
    )
    return Event.objects.create(
        organization=organization,
        name=f"{status}-{visibility}-{ended}",
        event_type=Event.EventType.PUBLIC,
        visibility=visibility,
        status=status,
        start=start,
        end=end,
    )


def _put(client: Client, organization: Organization, visibility: str) -> t.Any:
    url = reverse("api:edit_organization", kwargs={"slug": organization.slug})
    return client.put(url, data=json.dumps({"visibility": visibility}), content_type="application/json")


def _patch(client: Client, organization: Organization, visibility: str) -> t.Any:
    url = reverse("api:update_organization_profile", kwargs={"slug": organization.slug})
    return client.patch(url, data=json.dumps({"visibility": visibility}), content_type="application/json")


ROUTES = pytest.mark.parametrize("route", [_put, _patch], ids=["put", "patch-profile"])


@ROUTES
def test_lowering_to_staff_only_with_a_live_public_event_is_409(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "public")
    _event(organization, status="open", visibility="public")

    response = route(organization_owner_client, organization, "staff-only")

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "org_visibility_below_live_events"
    assert body["required_min"] == "unlisted"
    assert body["blocking_events"] == 1
    assert body["detail"]
    assert _org_visibility(organization) == "public"


@ROUTES
def test_ended_live_event_does_not_block(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "public")
    _event(organization, status="open", visibility="public", ended=True)

    response = route(organization_owner_client, organization, "staff-only")

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "staff-only"


@ROUTES
def test_draft_event_does_not_block(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "public")
    _event(organization, status="draft", visibility="public")

    response = route(organization_owner_client, organization, "staff-only")

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == "staff-only"


@ROUTES
def test_members_only_live_event_blocks_staff_only_but_not_members_only(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "unlisted")
    _event(organization, status="closed", visibility="members-only")

    refused = route(organization_owner_client, organization, "staff-only")
    assert refused.status_code == 409
    assert refused.json()["required_min"] == "members-only"
    assert refused.json()["blocking_events"] == 1
    assert _org_visibility(organization) == "unlisted"

    allowed = route(organization_owner_client, organization, "members-only")
    assert allowed.status_code == 200, allowed.content
    assert _org_visibility(organization) == "members-only"


@ROUTES
def test_staff_only_event_never_blocks(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "public")
    _event(organization, status="open", visibility="staff-only")

    response = route(organization_owner_client, organization, "staff-only")

    assert response.status_code == 200, response.content


@ROUTES
def test_private_is_rejected_for_an_org(
    organization_owner_client: Client, organization: Organization, route: t.Callable[..., t.Any]
) -> None:
    _set_org(organization, "public")

    response = route(organization_owner_client, organization, "private")

    assert response.status_code == 422
    assert _org_visibility(organization) == "public"


@ROUTES
@pytest.mark.parametrize(
    ("current", "sent"),
    [("members-only", "members-only"), ("staff-only", "staff-only"), ("staff-only", "members-only")],
    ids=["same-members-only", "same-staff-only", "raise-not-enough"],
)
def test_same_or_higher_visibility_saves_in_an_org_that_breaks_the_rule(
    organization_owner_client: Client,
    organization: Organization,
    route: t.Callable[..., t.Any],
    current: str,
    sent: str,
) -> None:
    """Only a lowering is refused: the PUT always sends ``visibility``, so an unchanged value must save (#1882)."""
    _set_org(organization, current)
    _event(organization, status="open", visibility="public")  # needs unlisted: the org breaks the rule today

    response = route(organization_owner_client, organization, sent)

    assert response.status_code == 200, response.content
    assert _org_visibility(organization) == sent
