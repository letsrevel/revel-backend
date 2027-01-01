"""Series-pass staff notices follow the per-event overrides of the covered events (#1917).

The recipient resolver gets the ids of the events the pass covers. A CANCELLED linked event is not
covered (#1494), so its override decides nothing.
"""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Event, HeldSeriesPass, Organization, OrganizationStaff, SeriesPass
from events.models.organization import PermissionsSchema
from events.service.series_pass_purchase import SeriesPassPurchaseService
from events.tests.test_series_pass.covered_events import CANCELLED
from events.tests.test_series_pass.covered_events import cover as _cover
from notifications.enums import NotificationType
from notifications.signals import series_pass as series_pass_signals

pytestmark = pytest.mark.django_db

TICKET_PERM = "manage_tickets"
SEND = "notifications.signals.notification_requested.send"
PURCHASED = NotificationType.STAFF_SERIES_PASS_PURCHASED
CANCELLED_TYPE = NotificationType.STAFF_SERIES_PASS_CANCELLED


def _make_staff(
    organization: Organization,
    email: str,
    default: dict[str, bool],
    overrides: dict[uuid.UUID, dict[str, bool]] | None = None,
) -> RevelUser:
    """Create a staff user with the given permission maps."""
    user = RevelUser.objects.create_user(username=email, email=email, password="pass")
    schema = PermissionsSchema.model_validate({"default": default, "event_overrides": overrides or {}})
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=schema.model_dump(mode="json"))
    return user


def _was_notified(send_mock: MagicMock, notification_type: NotificationType, user: RevelUser) -> bool:
    return any(
        call.kwargs.get("notification_type") == notification_type and call.kwargs.get("user") == user
        for call in send_mock.call_args_list
    )


@pytest.fixture
def held_pass(series_pass: SeriesPass, three_upcoming: list[Event], revel_user: RevelUser) -> HeldSeriesPass:
    held = SeriesPassPurchaseService(series_pass, revel_user).purchase()
    assert isinstance(held, HeldSeriesPass)
    return held


def _fire(kind: NotificationType, held_pass: HeldSeriesPass) -> MagicMock:
    with patch(SEND) as send:
        if kind == PURCHASED:
            series_pass_signals.send_series_pass_purchased(held_pass.id)
        else:
            series_pass_signals.send_series_pass_cancelled(held_pass.id, Decimal("0.00"), 0, "")
    return send


@pytest.mark.parametrize("kind", [PURCHASED, CANCELLED_TYPE])
class TestSeriesPassStaffNotices:
    def test_revoked_on_one_covered_event_is_skipped(
        self,
        kind: NotificationType,
        organization: Organization,
        held_pass: HeldSeriesPass,
        three_upcoming: list[Event],
    ) -> None:
        allowed = _make_staff(organization, "allowed@example.com", {TICKET_PERM: True})
        revoked = _make_staff(
            organization, "revoked@example.com", {TICKET_PERM: True}, {three_upcoming[0].id: {TICKET_PERM: False}}
        )
        send = _fire(kind, held_pass)
        assert _was_notified(send, kind, organization.owner)
        assert _was_notified(send, kind, allowed)
        assert not _was_notified(send, kind, revoked)

    def test_granted_on_all_covered_events_is_included(
        self,
        kind: NotificationType,
        organization: Organization,
        held_pass: HeldSeriesPass,
        three_upcoming: list[Event],
    ) -> None:
        granted = _make_staff(
            organization,
            "granted@example.com",
            {TICKET_PERM: False},
            {e.id: {TICKET_PERM: True} for e in three_upcoming},
        )
        send = _fire(kind, held_pass)
        assert _was_notified(send, kind, granted)

    def test_a_right_left_out_of_the_override_follows_the_default(
        self,
        kind: NotificationType,
        organization: Organization,
        held_pass: HeldSeriesPass,
        three_upcoming: list[Event],
    ) -> None:
        overrides = {three_upcoming[0].id: {"check_in_attendees": True}}
        on = _make_staff(organization, "on@example.com", {TICKET_PERM: True}, overrides)
        off = _make_staff(organization, "off@example.com", {TICKET_PERM: False}, overrides)
        send = _fire(kind, held_pass)
        assert _was_notified(send, kind, on)
        assert not _was_notified(send, kind, off)

    def test_override_on_a_cancelled_linked_event_is_ignored(
        self,
        kind: NotificationType,
        organization: Organization,
        series_pass: SeriesPass,
        held_pass: HeldSeriesPass,
    ) -> None:
        cancelled, _ = _cover(series_pass, "late-cancelled", days=11, status=CANCELLED)
        staff = _make_staff(
            organization, "staff@example.com", {TICKET_PERM: True}, {cancelled.id: {TICKET_PERM: False}}
        )
        send = _fire(kind, held_pass)
        assert _was_notified(send, kind, staff)
