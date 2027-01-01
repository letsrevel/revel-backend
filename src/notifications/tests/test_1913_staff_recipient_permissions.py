"""Staff notification recipients must follow the effective permission for the event (#1913).

``OrganizationStaff.permissions`` holds a default map plus per-event override maps. A permission that an override
names wins for that event; any other follows the default (#2137). These tests check that the recipient resolver and
the event-scoped signal paths use that rule, not the default map alone.
"""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitationRequest,
    EventRSVP,
    Organization,
    OrganizationQuestionnaire,
    OrganizationStaff,
    Ticket,
    TicketTier,
)
from events.models.organization import PermissionsSchema
from events.service import follow_service
from notifications.enums import NotificationType
from notifications.service.eligibility import NOTIFICATION_REQUIRED_PERMISSIONS, get_staff_for_notification
from questionnaires.models import Questionnaire, QuestionnaireSubmission

pytestmark = pytest.mark.django_db

TICKET_TYPE = NotificationType.STAFF_TICKET_CREATED
TICKET_PERM = "manage_tickets"


def _perms(
    default: dict[str, bool] | None = None,
    overrides: dict[uuid.UUID, dict[str, bool]] | None = None,
) -> dict[str, t.Any]:
    """Build a valid permissions JSON value from partial permission maps."""
    schema = PermissionsSchema.model_validate({"default": default or {}, "event_overrides": overrides or {}})
    return schema.model_dump(mode="json")


def _make_staff(
    organization: Organization,
    email: str,
    default: dict[str, bool] | None = None,
    overrides: dict[uuid.UUID, dict[str, bool]] | None = None,
) -> RevelUser:
    """Create a staff user with the given permission maps."""
    user = RevelUser.objects.create_user(username=email, email=email, password="pass")
    OrganizationStaff.objects.create(organization=organization, user=user, permissions=_perms(default, overrides))
    return user


def _was_notified(send_mock: MagicMock, notification_type: NotificationType, user: RevelUser) -> bool:
    """Whether ``user`` received ``notification_type`` on the patched signal."""
    return any(
        call.kwargs.get("notification_type") == notification_type and call.kwargs.get("user") == user
        for call in send_mock.call_args_list
    )


def _ids(organization: Organization, notification_type: NotificationType, event_id: uuid.UUID | None) -> set[uuid.UUID]:
    return {u.id for u in get_staff_for_notification(organization.id, notification_type, event_id=event_id)}


@pytest.fixture
def other_event(organization: Organization, public_event: Event) -> Event:
    """A second event of the same organization."""
    return Event.objects.create(
        organization=organization,
        name="Other Event",
        slug="other-event",
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        max_attendees=10,
        status="open",
        start=public_event.start,
        end=public_event.end,
    )


# --- 1. Resolver ---------------------------------------------------------------------------------------------


def test_default_on_override_off_is_excluded_for_that_event(organization: Organization, public_event: Event) -> None:
    on_staff = _make_staff(organization, "on@example.com", {TICKET_PERM: True})
    off_for_event = _make_staff(
        organization, "off@example.com", {TICKET_PERM: True}, {public_event.id: {TICKET_PERM: False}}
    )

    with_event = _ids(organization, TICKET_TYPE, public_event.id)
    without_event = _ids(organization, TICKET_TYPE, None)

    assert on_staff.id in with_event
    assert off_for_event.id not in with_event
    assert {on_staff.id, off_for_event.id} <= without_event  # the default map still decides without an event


def test_a_right_left_out_of_the_override_follows_the_default(organization: Organization, public_event: Event) -> None:
    overrides = {public_event.id: {"check_in_attendees": True}}
    on = _make_staff(organization, "left-out-on@example.com", {TICKET_PERM: True}, overrides)
    off = _make_staff(organization, "left-out-off@example.com", {TICKET_PERM: False}, overrides)

    recipients = _ids(organization, TICKET_TYPE, public_event.id)

    assert on.id in recipients
    assert off.id not in recipients


def test_default_off_override_on_is_included_for_that_event(organization: Organization, public_event: Event) -> None:
    plain_off = _make_staff(organization, "plain@example.com", {TICKET_PERM: False})
    on_for_event = _make_staff(
        organization, "ovr@example.com", {TICKET_PERM: False}, {public_event.id: {TICKET_PERM: True}}
    )

    with_event = _ids(organization, TICKET_TYPE, public_event.id)
    without_event = _ids(organization, TICKET_TYPE, None)

    assert on_for_event.id in with_event
    assert plain_off.id not in with_event
    assert on_for_event.id not in without_event
    assert plain_off.id not in without_event


def test_override_for_another_event_does_not_apply(
    organization: Organization, public_event: Event, other_event: Event
) -> None:
    default_on = _make_staff(
        organization, "d-on@example.com", {TICKET_PERM: True}, {other_event.id: {TICKET_PERM: False}}
    )
    default_off = _make_staff(
        organization, "d-off@example.com", {TICKET_PERM: False}, {other_event.id: {TICKET_PERM: True}}
    )

    ids = _ids(organization, TICKET_TYPE, public_event.id)

    assert default_on.id in ids
    assert default_off.id not in ids


def test_owner_is_included_when_no_staff_qualifies(organization: Organization, public_event: Event) -> None:
    nobody = _make_staff(organization, "nobody@example.com", {TICKET_PERM: False})

    ids = _ids(organization, TICKET_TYPE, public_event.id)

    assert organization.owner_id in ids
    assert nobody.id not in ids


def test_unmapped_type_returns_all_staff_and_owner(organization: Organization, public_event: Event) -> None:
    unmapped = NotificationType.EVENT_OPEN
    assert unmapped not in NOTIFICATION_REQUIRED_PERMISSIONS
    staff_a = _make_staff(organization, "a@example.com", {TICKET_PERM: False}, {public_event.id: {TICKET_PERM: False}})
    staff_b = _make_staff(organization, "b@example.com", {TICKET_PERM: True})
    outsider = RevelUser.objects.create_user(username="out@example.com", email="out@example.com", password="pass")

    ids = _ids(organization, unmapped, public_event.id)

    assert {staff_a.id, staff_b.id, organization.owner_id} <= ids
    assert outsider.id not in ids


def test_resolver_query_count_does_not_grow_with_staff(organization: Organization, public_event: Event) -> None:
    def count_queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            list(get_staff_for_notification(organization.id, TICKET_TYPE, event_id=public_event.id))
        return len(ctx)

    for i in range(3):
        _make_staff(organization, f"s{i}@example.com", {TICKET_PERM: True}, {public_event.id: {TICKET_PERM: i != 0}})
    small = count_queries()
    for i in range(3, 10):
        _make_staff(organization, f"s{i}@example.com", {TICKET_PERM: True}, {public_event.id: {TICKET_PERM: i != 3}})
    large = count_queries()

    assert len(_ids(organization, TICKET_TYPE, public_event.id)) == 9  # 8 qualifying staff + owner
    assert large == small


def test_required_permission_map_entries() -> None:
    for nt in (NotificationType.RSVP_CONFIRMATION, NotificationType.RSVP_UPDATED, NotificationType.RSVP_CANCELLED):
        assert NOTIFICATION_REQUIRED_PERMISSIONS[nt] == "invite_to_event"
    for nt in (NotificationType.ORGANIZATION_FOLLOWED, NotificationType.EVENT_SERIES_FOLLOWED):
        assert NOTIFICATION_REQUIRED_PERMISSIONS[nt] == "manage_members"


# --- 2. RSVP signals -----------------------------------------------------------------------------------------


@pytest.fixture
def rsvp_staff(organization: Organization, public_event: Event) -> dict[str, RevelUser]:
    """Staff with different effective ``invite_to_event`` values for ``public_event``."""
    return {
        "off": _make_staff(organization, "rsvp-off@example.com", {"invite_to_event": False}),
        "on": _make_staff(organization, "rsvp-on@example.com", {"invite_to_event": True}),
        "override_off": _make_staff(
            organization,
            "rsvp-ovr-off@example.com",
            {"invite_to_event": True},
            {public_event.id: {"invite_to_event": False}},
        ),
    }


def _assert_rsvp_recipients(
    send_mock: MagicMock,
    notification_type: NotificationType,
    organization: Organization,
    staff: dict[str, RevelUser],
) -> None:
    assert _was_notified(send_mock, notification_type, organization.owner)
    assert _was_notified(send_mock, notification_type, staff["on"])
    assert not _was_notified(send_mock, notification_type, staff["off"])
    assert not _was_notified(send_mock, notification_type, staff["override_off"])


def test_rsvp_confirmation_follows_effective_permission(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    rsvp_staff: dict[str, RevelUser],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            EventRSVP.objects.create(event=public_event, user=member_user, status=EventRSVP.RsvpStatus.YES)

    _assert_rsvp_recipients(send_mock, NotificationType.RSVP_CONFIRMATION, organization, rsvp_staff)


def test_rsvp_updated_follows_effective_permission(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    rsvp_staff: dict[str, RevelUser],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        rsvp = EventRSVP.objects.create(event=public_event, user=member_user, status=EventRSVP.RsvpStatus.YES)

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            rsvp.status = EventRSVP.RsvpStatus.NO
            rsvp.save()

    _assert_rsvp_recipients(send_mock, NotificationType.RSVP_UPDATED, organization, rsvp_staff)


def test_rsvp_cancelled_follows_effective_permission(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    rsvp_staff: dict[str, RevelUser],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        rsvp = EventRSVP.objects.create(event=public_event, user=member_user, status=EventRSVP.RsvpStatus.YES)

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            rsvp.delete()

    _assert_rsvp_recipients(send_mock, NotificationType.RSVP_CANCELLED, organization, rsvp_staff)


# --- 3. Ticket -----------------------------------------------------------------------------------------------


def test_staff_ticket_created_respects_event_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    allowed = _make_staff(organization, "t-on@example.com", {TICKET_PERM: True})
    blocked = _make_staff(
        organization, "t-off@example.com", {TICKET_PERM: True}, {public_event.id: {TICKET_PERM: False}}
    )
    tier = TicketTier.objects.create(
        event=public_event,
        name="Gate Tier",
        price=Decimal("0.00"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            Ticket.objects.create(
                event=public_event,
                tier=tier,
                user=member_user,
                status=Ticket.TicketStatus.ACTIVE,
                guest_name=member_user.get_display_name(),
            )

    assert _was_notified(send_mock, TICKET_TYPE, allowed)
    assert _was_notified(send_mock, TICKET_TYPE, organization.owner)
    assert not _was_notified(send_mock, TICKET_TYPE, blocked)


# --- 4. Questionnaire ----------------------------------------------------------------------------------------


def test_questionnaire_submitted_respects_event_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    perm = "evaluate_questionnaire"
    allowed = _make_staff(organization, "q-on@example.com", {perm: True})
    blocked = _make_staff(organization, "q-off@example.com", {perm: True}, {public_event.id: {perm: False}})
    questionnaire = Questionnaire.objects.create(name="Override Questionnaire", min_score=0)
    OrganizationQuestionnaire.objects.create(organization=organization, questionnaire=questionnaire)

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            QuestionnaireSubmission.objects.create(
                questionnaire=questionnaire,
                user=member_user,
                metadata={"source_event": {"event_id": str(public_event.id), "event_name": public_event.name}},
            )

    assert _was_notified(send_mock, NotificationType.QUESTIONNAIRE_SUBMITTED, allowed)
    assert _was_notified(send_mock, NotificationType.QUESTIONNAIRE_SUBMITTED, organization.owner)
    assert not _was_notified(send_mock, NotificationType.QUESTIONNAIRE_SUBMITTED, blocked)


# --- 5. Invitation request -----------------------------------------------------------------------------------


def test_invitation_request_respects_event_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    perm = "invite_to_event"
    allowed = _make_staff(organization, "i-on@example.com", {perm: True})
    blocked = _make_staff(organization, "i-off@example.com", {perm: True}, {public_event.id: {perm: False}})

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            EventInvitationRequest.objects.create(event=public_event, user=member_user)

    assert _was_notified(send_mock, NotificationType.INVITATION_REQUEST_CREATED, allowed)
    assert _was_notified(send_mock, NotificationType.INVITATION_REQUEST_CREATED, organization.owner)
    assert not _was_notified(send_mock, NotificationType.INVITATION_REQUEST_CREATED, blocked)


# --- 6. Follow -----------------------------------------------------------------------------------------------


def test_organization_followed_requires_manage_members(
    organization: Organization,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    allowed = _make_staff(organization, "f-on@example.com", {"manage_members": True})
    blocked = _make_staff(organization, "f-off@example.com", {"manage_members": False})
    organization.visibility = Organization.Visibility.PUBLIC
    organization.save()

    with patch("notifications.signals.notification_requested.send") as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            follow_service.follow_organization(member_user, organization)

    assert _was_notified(send_mock, NotificationType.ORGANIZATION_FOLLOWED, allowed)
    assert _was_notified(send_mock, NotificationType.ORGANIZATION_FOLLOWED, organization.owner)
    assert not _was_notified(send_mock, NotificationType.ORGANIZATION_FOLLOWED, blocked)
