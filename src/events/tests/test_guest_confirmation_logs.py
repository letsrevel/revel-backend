"""The guest confirmation emails log the organization they are sent for, resolved from the token (#1504)."""

import typing as t
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from events.tasks import attendees

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("task", "args"),
    [
        (attendees.send_guest_rsvp_confirmation, ("g@example.com", "tok", "Event")),
        (attendees.send_guest_ticket_confirmation, ("g@example.com", "tok", "Event", "Tier")),
    ],
)
def test_the_logs_carry_the_resolved_organization_id(task: t.Any, args: tuple[str, ...]) -> None:
    org = SimpleNamespace(id="org-123")
    with (
        patch.object(attendees, "_confirmation_org", return_value=org),
        patch.object(attendees, "frontend_base_url_for", return_value="https://app.example"),
        patch.object(attendees, "_tenant_sender", return_value={}),
        patch.object(attendees, "send_email"),
        capture_logs() as logs,
    ):
        task(*args)

    events = {e["event"]: e for e in logs if e["event"].startswith("guest_")}
    assert len(events) == 2
    assert all(e["organization_id"] == "org-123" for e in events.values())
    assert all("g@example.com" not in str(e) for e in events.values())
