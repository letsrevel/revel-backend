"""``publish_event`` and the org-visibility rule (#1882): the tool wraps ``update_event_status``."""

from datetime import timedelta

import pytest
from django.utils import timezone

from events.models import Event, Organization
from mcp_server import tools
from mcp_server.tests.conftest import McpClient

pytestmark = pytest.mark.django_db


@pytest.fixture
def public_draft(organization: Organization) -> Event:
    Organization.objects.filter(pk=organization.pk).update(visibility="staff-only")
    now = timezone.now()
    return Event.objects.create(
        organization=organization,
        name="Draft",
        slug="draft-1882",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.DRAFT,
        start=now + timedelta(days=1),
        end=now + timedelta(days=1, hours=2),
    )


def test_publish_event_input_schema_has_org_visibility() -> None:
    assert "org_visibility" in tools.input_schema(tools.BY_NAME["publish_event"])["properties"]


def test_publish_in_a_too_low_org_is_a_409_tool_error(mcp: McpClient, public_draft: Event) -> None:
    result = mcp.call("publish_event", {"event_id": str(public_draft.id), "confirm": True})

    assert result["isError"] is True
    out = result["structuredContent"]
    assert out["status"] == 409
    assert "unlisted" in out["detail"]
    assert out["code"] == "org_visibility_too_low"
    assert out["required_min"] == "unlisted"
    assert out["current"] == "staff-only"
    assert out["allowed"] == ["public", "unlisted"]
    assert out["can_change_org"] is True
    public_draft.refresh_from_db()
    assert public_draft.status == Event.EventStatus.DRAFT


def test_publish_event_forwards_org_visibility(mcp: McpClient, public_draft: Event, organization: Organization) -> None:
    result = mcp.call(
        "publish_event", {"event_id": str(public_draft.id), "confirm": True, "org_visibility": "unlisted"}
    )

    assert "isError" not in result, result
    public_draft.refresh_from_db()
    organization.refresh_from_db()
    assert public_draft.status == Event.EventStatus.OPEN
    assert organization.visibility == "unlisted"
