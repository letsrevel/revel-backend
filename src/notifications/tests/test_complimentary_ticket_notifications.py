"""Creation notifications for a complimentary ticket (#1961)."""

import typing as t
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, EventInvitation, Organization, Ticket, TicketTier
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from notifications.enums import NotificationType
from notifications.signals.ticket import send_batch_ticket_created_notifications

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod
CaptureOnCommit = Callable[..., t.Any]


@pytest.fixture
def event(organization: Organization) -> Event:
    """Open public event with no per-user cap."""
    return Event.objects.create(
        organization=organization,
        name="Comp Night",
        slug="comp-night",
        event_type=Event.EventType.PUBLIC,
        start=timezone.now() + timedelta(days=7),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
        max_tickets_per_user=None,
        requires_ticket=True,
    )


def _tier(event: Event, method: str) -> TicketTier:
    return TicketTier.objects.create(
        event=event,
        name=f"T-{method}",
        price=Decimal("0") if method == PM.FREE else Decimal("40.00"),
        currency="EUR",
        payment_method=method,
        total_quantity=10,
    )


def _checkout(event: Event, tier: TicketTier, user: RevelUser, waived: bool, capture: CaptureOnCommit) -> t.Any:
    """Run the checkout with on_commit callbacks executed; return (holder_mock, staff_mock, result)."""
    if waived:
        EventInvitation.objects.create(event=event, user=user, waives_purchase=True)
    group = CartGroup(tier=tier, items=[TicketPurchaseItem(guest_name="G")])
    with (
        patch("notifications.signals.ticket.notify_org_staff") as staff_mock,
        patch("notifications.signals.ticket.notification_requested.send") as send_mock,
        capture(execute=True),
    ):
        result = BatchTicketService(event, user=user, groups=[group]).create_batch()
    return send_mock, staff_mock, result


def _holder_created(send_mock: t.Any) -> list[t.Any]:
    return [c for c in send_mock.call_args_list if c.kwargs["notification_type"] == NotificationType.TICKET_CREATED]


def _staff_created(staff_mock: t.Any) -> list[t.Any]:
    return [
        c for c in staff_mock.call_args_list if c.kwargs["notification_type"] == NotificationType.STAFF_TICKET_CREATED
    ]


def test_online_comp_notifies_holder_and_staff(
    event: Event, member_user: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """A comp on an ONLINE tier has no Payment to confirm it, so creation must notify (it sent nothing before)."""
    tier = _tier(event, PM.ONLINE)
    send_mock, staff_mock, result = _checkout(event, tier, member_user, True, django_capture_on_commit_callbacks)
    assert isinstance(result, list)
    assert result[0].status == Ticket.TicketStatus.ACTIVE
    holder, staff = _holder_created(send_mock), _staff_created(staff_mock)
    assert len(holder) == 1
    assert len(staff) == 1
    assert holder[0].kwargs["user"] == member_user
    context = holder[0].kwargs["context"]
    assert context["ticket_id"] == str(result[0].id)
    assert context["ticket_status"] == Ticket.TicketStatus.ACTIVE
    assert context["tier_price"] == "0.00"


def test_offline_comp_notifies_holder_and_staff_once(
    event: Event, member_user: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """A comp on an OFFLINE tier notifies once, with an ACTIVE ticket (not a pending-payment one)."""
    tier = _tier(event, PM.OFFLINE)
    send_mock, staff_mock, result = _checkout(event, tier, member_user, True, django_capture_on_commit_callbacks)
    holder = _holder_created(send_mock)
    assert len(holder) == 1
    assert len(_staff_created(staff_mock)) == 1
    assert holder[0].kwargs["context"]["ticket_status"] == Ticket.TicketStatus.ACTIVE
    assert holder[0].kwargs["context"]["tier_price"] == "0.00"


def test_free_flag_overrides_online_gate(event: Event, member_user: RevelUser) -> None:
    """Unit: ``free=True`` sends for an ONLINE-tier ticket; the default sends nothing."""
    tier = _tier(event, PM.ONLINE)
    ticket = Ticket.objects.create(
        event=event, tier=tier, user=member_user, guest_name="G", status=Ticket.TicketStatus.ACTIVE
    )
    with patch("notifications.signals.ticket.notify_org_staff"):
        with patch("notifications.signals.ticket.notification_requested.send") as send_mock:
            send_batch_ticket_created_notifications([ticket])
        assert send_mock.call_count == 0
        with patch("notifications.signals.ticket.notification_requested.send") as send_mock:
            send_batch_ticket_created_notifications([ticket], free=True)
        assert send_mock.call_count == 1


def test_online_reservation_without_waiver_sends_nothing_at_creation(
    event: Event, member_user: RevelUser, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """A normal ONLINE reservation is a PENDING ticket; the payment service notifies later, not creation."""
    tier = _tier(event, PM.ONLINE)
    with patch("stripe.checkout.Session.create") as create:
        create.return_value.id = "cs_test"
        create.return_value.url = "https://stripe.test/pay"
        organization = event.organization
        organization.stripe_account_id = "acct_test123"
        organization.stripe_charges_enabled = True
        organization.stripe_details_submitted = True
        organization.save()
        send_mock, staff_mock, result = _checkout(event, tier, member_user, False, django_capture_on_commit_callbacks)
    assert isinstance(result, tuple)
    assert result[0][0].status == Ticket.TicketStatus.PENDING
    assert _holder_created(send_mock) == []
    assert _staff_created(staff_mock) == []
