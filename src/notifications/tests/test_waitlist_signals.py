"""Tests for waitlist notification signals."""

from unittest.mock import MagicMock, patch

import pytest
from pytest_django import DjangoCaptureOnCommitCallbacks

from accounts.models import RevelUser
from events.models import Event, EventWaitList, Ticket, TicketTier
from notifications.enums import NotificationType

pytestmark = pytest.mark.django_db


# ===== Helper Fixtures =====


@pytest.fixture
def online_tier(public_event: Event) -> TicketTier:
    """A ticket tier with online payment."""
    # Ensure event is configured for capacity testing
    public_event.max_attendees = 2
    public_event.waitlist_open = True
    public_event.save()

    return TicketTier.objects.create(
        event=public_event,
        name="Online Tier",
        price=10.00,
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )


@pytest.fixture
def offline_tier(public_event: Event) -> TicketTier:
    """A ticket tier with offline payment."""
    # Ensure event is configured for capacity testing
    public_event.max_attendees = 2
    public_event.waitlist_open = True
    public_event.save()

    return TicketTier.objects.create(
        event=public_event,
        name="Offline Tier",
        price=10.00,
        payment_method=TicketTier.PaymentMethod.OFFLINE,
    )


# ===== Ticket Signal Tests =====


class TestTicketWaitlistRemoval:
    """Test automatic removal from waitlist when tickets are created/activated."""

    def test_online_payment_ticket_pending_does_not_remove_from_waitlist(
        self,
        public_event: Event,
        online_tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Test that PENDING tickets with online payment don't remove from waitlist.

        For online payment tickets, users should remain on the waitlist until
        payment is completed and ticket becomes ACTIVE.
        """
        # Arrange
        EventWaitList.objects.create(event=public_event, user=member_user)

        # Act - Create PENDING ticket with online payment
        with django_capture_on_commit_callbacks(execute=True):
            Ticket.objects.create(
                guest_name="Test Guest",
                event=public_event,
                user=member_user,
                tier=online_tier,
                status=Ticket.TicketStatus.PENDING,
            )

        # Assert - User still on waitlist
        assert EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_online_payment_ticket_active_removes_from_waitlist(
        self,
        public_event: Event,
        online_tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Test that ACTIVE tickets with online payment remove from waitlist.

        When an online payment is completed and ticket becomes ACTIVE,
        the user should be removed from the waitlist.
        """
        # Arrange
        EventWaitList.objects.create(event=public_event, user=member_user)

        # Act - Create ACTIVE ticket (payment completed)
        with django_capture_on_commit_callbacks(execute=True):
            Ticket.objects.create(
                guest_name="Test Guest",
                event=public_event,
                user=member_user,
                tier=online_tier,
                status=Ticket.TicketStatus.ACTIVE,
            )

        # Assert - User removed from waitlist
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_offline_payment_ticket_pending_removes_from_waitlist(
        self,
        public_event: Event,
        offline_tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Test that PENDING tickets with offline payment remove from waitlist.

        For offline payment, the spot is reserved immediately when ticket is created
        as PENDING, so user should be removed from waitlist.
        """
        # Arrange
        EventWaitList.objects.create(event=public_event, user=member_user)

        # Act - Create PENDING ticket with offline payment
        with django_capture_on_commit_callbacks(execute=True):
            Ticket.objects.create(
                guest_name="Test Guest",
                event=public_event,
                user=member_user,
                tier=offline_tier,
                status=Ticket.TicketStatus.PENDING,
            )

        # Assert - User removed from waitlist
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()

    def test_ticket_activation_removes_from_waitlist(
        self,
        public_event: Event,
        online_tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Test that activating a PENDING ticket removes from waitlist.

        When an online payment ticket transitions from PENDING to ACTIVE,
        the user should be removed from the waitlist.
        """
        # Arrange
        EventWaitList.objects.create(event=public_event, user=member_user)
        with django_capture_on_commit_callbacks(execute=True):
            ticket = Ticket.objects.create(
                guest_name="Test Guest",
                event=public_event,
                user=member_user,
                tier=online_tier,
                status=Ticket.TicketStatus.PENDING,
            )

        # Act - Activate the ticket (payment completed)
        with django_capture_on_commit_callbacks(execute=True):
            ticket.status = Ticket.TicketStatus.ACTIVE
            ticket.save()

        # Assert - User removed from waitlist
        assert not EventWaitList.objects.filter(event=public_event, user=member_user).exists()


class TestTicketCancellationNotifications:
    """Test waitlist notifications when tickets are cancelled."""

    @patch("notifications.signals.waitlist.notification_requested.send")
    def test_ticket_cancellation_does_not_notify_when_not_full(
        self,
        mock_signal: MagicMock,
        public_event: Event,
        online_tier: TicketTier,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """Test that cancelling a ticket doesn't notify when event wasn't full.

        If the event has available capacity before cancellation, waitlist
        should not be notified (they should have already been notified when
        the spot first became available).
        """
        # Arrange - Event NOT at capacity (only 1 ticket, capacity is 2)
        ticket = Ticket.objects.create(
            guest_name="Test Guest",
            event=public_event,
            user=member_user,
            tier=online_tier,
            status=Ticket.TicketStatus.ACTIVE,
        )

        # Add user to waitlist
        waitlist_user = RevelUser.objects.create_user(
            username="waitlist@example.com",
            email="waitlist@example.com",
            password="pass",
        )
        EventWaitList.objects.create(event=public_event, user=waitlist_user)

        mock_signal.reset_mock()

        # Act - Cancel the ticket (event was already not full)
        with django_capture_on_commit_callbacks(execute=True):
            ticket.status = Ticket.TicketStatus.CANCELLED
            ticket.save()

        # Assert - Waitlist was NOT notified (event wasn't full before)
        # Filter for WAITLIST_SPOT_AVAILABLE notifications only (ignore TICKET_CANCELLED)
        waitlist_calls = [
            call
            for call in mock_signal.call_args_list
            if call[1].get("notification_type") == NotificationType.WAITLIST_SPOT_AVAILABLE
        ]
        assert len(waitlist_calls) == 0


@patch("notifications.signals.waitlist.notification_requested.send")
def test_offline_refund_notifies_the_waitlist_once(
    mock_signal: MagicMock,
    public_event: Event,
    offline_tier: TicketTier,
    member_user: RevelUser,
    nonmember_user: RevelUser,
    regular_user: RevelUser,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    """The refund saves the cancelled ticket a second time: that save must not notify again."""
    from decimal import Decimal

    from events.service.ticket_service import mark_offline_ticket_refunded

    ticket = Ticket.objects.create(
        guest_name="Paid Guest",
        event=public_event,
        user=member_user,
        tier=offline_tier,
        status=Ticket.TicketStatus.ACTIVE,
        price_paid=Decimal("10.00"),
    )
    Ticket.objects.create(
        guest_name="Other Guest",
        event=public_event,
        user=nonmember_user,
        tier=offline_tier,
        status=Ticket.TicketStatus.ACTIVE,
    )
    waitlist_user = RevelUser.objects.create_user(
        username="refund-waitlist@example.com", email="refund-waitlist@example.com", password="pass"
    )
    EventWaitList.objects.create(event=public_event, user=waitlist_user)

    with django_capture_on_commit_callbacks(execute=True):
        mark_offline_ticket_refunded(ticket, cancelled_by=regular_user)  # the organization's owner

    spot_notices = [
        c
        for c in mock_signal.call_args_list
        if c.kwargs.get("notification_type") == NotificationType.WAITLIST_SPOT_AVAILABLE
    ]
    assert len(spot_notices) == 1
