"""Group tickets (#1770): regression tests for the external review findings (waitlist notice, door price, webhooks)."""

import typing as t
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import Event, EventWaitList, Organization, Ticket, TicketTier
from events.service import ticket_service
from events.service.check_in_service import check_in_ticket
from events.tests.test_service.group_ticket_helpers import buy_group, lead_and_companions, make_event, make_tier
from notifications.enums import NotificationType
from webhooks.models import OutboundEvent
from webhooks.service import org_events

pytestmark = pytest.mark.django_db


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


def _spot_notices(mock_send: MagicMock) -> list[t.Any]:
    return [
        c
        for c in mock_send.call_args_list
        if c.kwargs.get("notification_type") == NotificationType.WAITLIST_SPOT_AVAILABLE
    ]


@pytest.fixture
def full_event(event: Event, nonmember_user: RevelUser) -> Event:
    """Capacity 3, a passive waitlist with one user."""
    Event.objects.filter(pk=event.pk).update(max_attendees=3, waitlist_open=True)
    event.refresh_from_db()
    EventWaitList.objects.create(event=event, user=nonmember_user)
    return event


class TestWaitlistNoticeCountsPlaces:
    """The passive "spot available" notice for single tickets (#1770).

    The group-ticket cases were removed: a group tier and an open waitlist cannot coexist any more.
    """

    def test_single_tickets_of_one_buyer_still_notify_once(
        self,
        full_event: Event,
        member_user: RevelUser,
        django_capture_on_commit_callbacks: t.Any,
    ) -> None:
        tier = make_tier(full_event, TicketTier.PaymentMethod.FREE, size=1, price=Decimal("0.00"))
        tickets = [
            Ticket.objects.create(
                event=full_event, user=member_user, tier=tier, status=Ticket.TicketStatus.ACTIVE, guest_name=f"G{i}"
            )
            for i in range(3)
        ]

        with patch("notifications.signals.waitlist.notification_requested.send") as send:
            with django_capture_on_commit_callbacks(execute=True):
                tickets[0].status = Ticket.TicketStatus.CANCELLED
                tickets[0].save()

        assert len(_spot_notices(send)) == 1


class TestCheckInReturnsTheConfirmedPrice:
    """E6: the scanned PENDING group member returns the typed price on the instance (#1770)."""

    def test_pending_pwyc_group_lead_scan_returns_the_typed_price(
        self, event: Event, member_user: RevelUser, organization_owner_user: RevelUser
    ) -> None:
        tier = make_tier(
            event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
        )
        tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
        lead, _ = lead_and_companions(tickets)

        result = check_in_ticket(event, lead.pk, organization_owner_user, price_paid=Decimal("12.50"))

        assert result.pk == lead.pk
        assert result.price_paid == Decimal("12.50")


class TestWasSoldForGroups:
    """E10: a group is sold and cancelled once, from its lead (#1770)."""

    @pytest.fixture(autouse=True)
    def _org_events_on(self, settings: t.Any) -> None:
        settings.WEBHOOKS_ORG_ENABLED = True

    @staticmethod
    def _cancelled() -> int:
        return OutboundEvent.objects.filter(type="ticket.cancelled").count()

    def test_a_confirmed_then_unconfirmed_group_cancelled_by_the_organizer_emits(
        self, event: Event, member_user: RevelUser, organization_owner_user: RevelUser
    ) -> None:
        tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, _ = lead_and_companions(tickets)

        def loaded() -> Ticket:
            return Ticket.objects.select_related("tier").get(pk=lead.pk)

        ticket_service.confirm_ticket_payment(loaded())
        ticket_service.unconfirm_ticket_payment(loaded())
        assert Ticket.objects.get(pk=lead.pk).status == Ticket.TicketStatus.PENDING
        # The sale is keyed by the lowest id of the group's rows, which may be a companion; was_sold reads the group.
        expected_key = f"ticket.sold:{min(str(tk.pk) for tk in tickets)}"
        assert OutboundEvent.objects.get(type="ticket.sold").dedup_key == expected_key
        assert org_events.was_sold(Ticket.objects.get(pk=lead.pk))

        ticket_service.cancel_offline_ticket(loaded(), cancelled_by=organization_owner_user)

        assert self._cancelled() == 1
        assert OutboundEvent.objects.get(type="ticket.cancelled").payload["group_size"] == 3

    def test_a_never_sold_pending_group_cancelled_emits_nothing(
        self, event: Event, member_user: RevelUser, organization_owner_user: RevelUser
    ) -> None:
        tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, _ = lead_and_companions(tickets)

        ticket_service.cancel_offline_ticket(
            Ticket.objects.select_related("tier").get(pk=lead.pk), cancelled_by=organization_owner_user
        )

        assert self._cancelled() == 0
