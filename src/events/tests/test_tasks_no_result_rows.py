"""Email tasks that take a one-time token as an argument keep no result row (#1733)."""

import pytest

from events.tasks import (
    send_guest_rsvp_confirmation,
    send_guest_ticket_confirmation,
    send_organization_contact_email_verification,
)


@pytest.mark.parametrize(
    "task",
    [send_guest_rsvp_confirmation, send_guest_ticket_confirmation, send_organization_contact_email_verification],
)
def test_token_email_task_stores_no_task_result(task: object) -> None:
    """``CELERY_RESULT_EXTENDED`` would keep the token and the address in the result row."""
    assert task.ignore_result is True  # type: ignore[attr-defined]
