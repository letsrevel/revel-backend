"""Staff recipients follow the effective event permission on the remaining call sites (#1913).

``test_1913_staff_recipient_permissions.py`` covers the resolver and the RSVP, ticket-created,
questionnaire, invitation-request and organization-follow paths. These tests cover the other
event-scoped call sites. Each test has three users: staff with the permission on and an event
override off (not notified), staff with the permission on and no override (notified), and the owner.
"""

import typing as t
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Dispute, Event, EventSeries, Organization, Payment, Ticket, TicketTier
from events.service import follow_service
from notifications.enums import NotificationType
from notifications.signals import payment as payment_signals
from notifications.signals import ticket as ticket_signals
from notifications.tests.test_1913_staff_recipient_permissions import TICKET_PERM, _make_staff, _was_notified

pytestmark = pytest.mark.django_db

SEND = "notifications.signals.notification_requested.send"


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


@pytest.fixture
def allowed_staff(organization: Organization) -> RevelUser:
    """Staff with ``manage_tickets`` on by default and no override."""
    return _make_staff(organization, "allowed@example.com", {TICKET_PERM: True})


@pytest.fixture
def blocked_staff(organization: Organization, public_event: Event) -> RevelUser:
    """Staff with ``manage_tickets`` on by default and off for ``public_event``."""
    return _make_staff(
        organization, "blocked@example.com", {TICKET_PERM: True}, {public_event.id: {TICKET_PERM: False}}
    )


def _assert_recipients(
    send_mock: MagicMock,
    notification_type: NotificationType,
    organization: Organization,
    allowed: RevelUser,
    blocked: RevelUser,
) -> None:
    assert _was_notified(send_mock, notification_type, organization.owner)
    assert _was_notified(send_mock, notification_type, allowed)
    assert not _was_notified(send_mock, notification_type, blocked)


def _tier(event: Event, payment_method: TicketTier.PaymentMethod = TicketTier.PaymentMethod.FREE) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=f"Tier {uuid.uuid4().hex[:6]}",
        price=Decimal("0.00") if payment_method == TicketTier.PaymentMethod.FREE else Decimal("10.00"),
        currency="EUR",
        payment_method=payment_method,
    )


def _ticket(
    event: Event,
    user: RevelUser,
    status: Ticket.TicketStatus = Ticket.TicketStatus.ACTIVE,
    tier: TicketTier | None = None,
) -> Ticket:
    return Ticket.objects.create(
        event=event,
        tier=tier or _tier(event),
        user=user,
        status=status,
        guest_name=user.get_display_name(),
    )


def _payment(ticket: Ticket, intent: str, status: Payment.PaymentStatus = Payment.PaymentStatus.SUCCEEDED) -> Payment:
    return Payment.objects.create(
        ticket=ticket,
        user=ticket.user,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.00"),
        currency="EUR",
        status=status,
        stripe_session_id=f"cs_test_{ticket.id}",
        stripe_payment_intent_id=intent,
    )


# --- 1. Refund of a ticket payment ---------------------------------------------------------------------------


def test_ticket_refunded_respects_event_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    payment = _payment(_ticket(public_event, member_user), "pi_refunded")

    with patch(SEND) as send_mock, django_capture_on_commit_callbacks(execute=True):
        payment.status = Payment.PaymentStatus.REFUNDED
        payment.save()

    _assert_recipients(send_mock, NotificationType.STAFF_TICKET_REFUNDED, organization, allowed_staff, blocked_staff)


# --- 2. Unmatched refund -------------------------------------------------------------------------------------


def _send_unmatched(candidates: list[Payment]) -> None:
    payment_signals.send_refund_unmatched(
        payment_intent_id="pi_unmatched",
        refund_id="re_1",
        refund_amount=Decimal("10.00"),
        currency="EUR",
        reason="ambiguous",
        candidates=candidates,
    )


def test_refund_unmatched_single_event_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    candidates = [_payment(_ticket(public_event, member_user), "pi_unmatched")]

    with patch(SEND) as send_mock:
        _send_unmatched(candidates)

    _assert_recipients(send_mock, NotificationType.REFUND_UNMATCHED, organization, allowed_staff, blocked_staff)


def test_refund_unmatched_two_events_needs_permission_on_each(
    organization: Organization,
    public_event: Event,
    other_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    """A charge that spans two events (series pass) needs the permission on both events."""
    default_off = _make_staff(organization, "default-off@example.com", {TICKET_PERM: False})
    candidates = [
        _payment(_ticket(public_event, member_user), "pi_unmatched"),
        _payment(_ticket(other_event, member_user), "pi_unmatched"),
    ]
    with patch(SEND) as send_mock:
        _send_unmatched(candidates)

    assert _was_notified(send_mock, NotificationType.REFUND_UNMATCHED, organization.owner)
    assert _was_notified(send_mock, NotificationType.REFUND_UNMATCHED, allowed_staff)
    assert not _was_notified(send_mock, NotificationType.REFUND_UNMATCHED, blocked_staff)  # override OFF on one event
    assert not _was_notified(send_mock, NotificationType.REFUND_UNMATCHED, default_off)


# --- 3. Failed refund ----------------------------------------------------------------------------------------


def test_refund_failed_with_ticket_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    ticket = _ticket(public_event, member_user)

    with patch(SEND) as send_mock:
        payment_signals.send_refund_failed(
            organization=organization,
            refund_id="re_failed",
            payment_intent_id="pi_failed",
            refund_amount=Decimal("10.00"),
            currency="EUR",
            failure_reason="expired_or_canceled_card",
            holder_name="Holder",
            holder_email=member_user.email,
            ticket=ticket,
        )

    _assert_recipients(send_mock, NotificationType.REFUND_FAILED, organization, allowed_staff, blocked_staff)


def test_refund_failed_grouped_refund_needs_permission_on_each_event(
    organization: Organization,
    public_event: Event,
    other_event: Event,
    member_user: RevelUser,
) -> None:
    """A refund that spans two events (series pass) goes only to staff with the permission on both."""
    one_event_only = _make_staff(
        organization, "one@example.com", {TICKET_PERM: False}, {public_event.id: {TICKET_PERM: True}}
    )
    both_events = _make_staff(
        organization,
        "both@example.com",
        {TICKET_PERM: False},
        {public_event.id: {TICKET_PERM: True}, other_event.id: {TICKET_PERM: True}},
    )
    ticket = _ticket(public_event, member_user)

    with patch(SEND) as send_mock:
        payment_signals.send_refund_failed(
            organization=organization,
            refund_id="re_grouped",
            payment_intent_id="pi_grouped",
            refund_amount=Decimal("20.00"),
            currency="EUR",
            failure_reason="expired_or_canceled_card",
            holder_name="Holder",
            holder_email=member_user.email,
            ticket=ticket,
            event_ids={public_event.id, other_event.id},
        )

    assert _was_notified(send_mock, NotificationType.REFUND_FAILED, organization.owner)
    assert _was_notified(send_mock, NotificationType.REFUND_FAILED, both_events)
    assert not _was_notified(send_mock, NotificationType.REFUND_FAILED, one_event_only)


# --- 4. Payment dispute --------------------------------------------------------------------------------------


def test_payment_disputed_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    _payment(_ticket(public_event, member_user), "pi_disputed")
    dispute = Dispute.objects.create(
        organization=organization,
        stripe_dispute_id="dp_1",
        stripe_payment_intent_id="pi_disputed",
        amount=Decimal("10.00"),
        currency="EUR",
        reason="fraudulent",
        status=Dispute.DisputeStatus.NEEDS_RESPONSE,
    )

    with patch(SEND) as send_mock:
        payment_signals.send_payment_disputed(dispute=dispute, outcome="opened")

    _assert_recipients(send_mock, NotificationType.STAFF_PAYMENT_DISPUTED, organization, allowed_staff, blocked_staff)


# --- 5. Event refund summary ---------------------------------------------------------------------------------


def test_event_refund_summary_respects_override(
    organization: Organization,
    public_event: Event,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    with patch(SEND) as send_mock:
        payment_signals.send_event_refund_summary(event=public_event, cancelled=2, refunded=2, failed=0, still_active=0)

    _assert_recipients(send_mock, NotificationType.EVENT_REFUND_SUMMARY, organization, allowed_staff, blocked_staff)


# --- 6. Ticket paths -----------------------------------------------------------------------------------------


def test_batch_ticket_created_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
) -> None:
    tier = _tier(public_event)
    tickets = [_ticket(public_event, member_user, tier=tier) for _ in range(2)]

    with patch(SEND) as send_mock:
        ticket_signals.send_batch_ticket_created_notifications(tickets)

    _assert_recipients(send_mock, NotificationType.STAFF_TICKET_CREATED, organization, allowed_staff, blocked_staff)


def test_ticket_cancelled_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    ticket = _ticket(public_event, member_user)

    with patch(SEND) as send_mock, django_capture_on_commit_callbacks(execute=True):
        ticket.status = Ticket.TicketStatus.CANCELLED
        ticket.save()

    _assert_recipients(send_mock, NotificationType.STAFF_TICKET_CANCELLED, organization, allowed_staff, blocked_staff)


def test_ticket_pending_to_active_respects_override(
    organization: Organization,
    public_event: Event,
    member_user: RevelUser,
    allowed_staff: RevelUser,
    blocked_staff: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    ticket = _ticket(public_event, member_user, status=Ticket.TicketStatus.PENDING)

    with patch(SEND) as send_mock, django_capture_on_commit_callbacks(execute=True):
        ticket.status = Ticket.TicketStatus.ACTIVE
        ticket.save()

    _assert_recipients(send_mock, NotificationType.STAFF_TICKET_CREATED, organization, allowed_staff, blocked_staff)


# --- 7. Series follow ----------------------------------------------------------------------------------------


def test_event_series_followed_requires_manage_members(
    organization: Organization,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    allowed = _make_staff(organization, "sf-on@example.com", {"manage_members": True})
    blocked = _make_staff(organization, "sf-off@example.com", {"manage_members": False})
    organization.visibility = Organization.Visibility.PUBLIC
    organization.save()
    series = EventSeries.objects.create(organization=organization, name="Series", slug="series")

    with patch(SEND) as send_mock:
        with django_capture_on_commit_callbacks(execute=True):
            follow_service.follow_event_series(member_user, series)

    assert _was_notified(send_mock, NotificationType.EVENT_SERIES_FOLLOWED, allowed)
    assert _was_notified(send_mock, NotificationType.EVENT_SERIES_FOLLOWED, organization.owner)
    assert not _was_notified(send_mock, NotificationType.EVENT_SERIES_FOLLOWED, blocked)
