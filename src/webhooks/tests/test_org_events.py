# ruff: noqa: F811, PLC2701
"""The organization-scope events are emitted from the real service entry points (#1683)."""

import io
import json
import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
import stripe
from django.db import connection
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Event,
    EventRSVP,
    EventSeries,
    HeldSeriesPass,
    Organization,
    OrganizationContactMessage,
    OrganizationMembershipRequest,
    Payment,
    Refund,
    Ticket,
    TicketTier,
)
from events.service import cancellation_service, rsvp_admin_service, ticket_service
from events.service.batch_ticket_service import BatchTicketService
from events.service.event_manager import EventManager
from events.service.membership_manager.service import apply_for_membership
from events.service.organization_service.contact import create_contact_message
from events.service.organization_service.membership import create_membership_request
from events.service.stripe_webhooks import StripeEventHandler, handle_event
from events.suppression import suppress_outbound_events
from events.tests.conftest import (  # noqa: F401  (fixtures)
    event,
    event_series,
    member_user,
    organization,
    organization_owner_user,
    payment_factory,
    public_user,
    ticket_factory,
    tier_factory,
)
from events.tests.test_series_pass.test_backfill import _completed_checkout_event, _make_pass
from webhooks.catalog import build_envelope
from webhooks.models import Destination, OutboundEvent
from webhooks.service import org_events

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _org_events_on(settings: t.Any) -> t.Iterator[None]:
    settings.WEBHOOKS_ORG_ENABLED = True
    with mock.patch("webhooks.tasks.fan_out.delay"):
        yield


def _events(type_: str) -> list[OutboundEvent]:
    return list(OutboundEvent.objects.filter(type=type_).order_by("created_at"))


def _stripe_event(event_type: str, obj: dict[str, t.Any], event_id: str) -> stripe.Event:
    payload = {"id": event_id, "type": event_type, "livemode": False, "data": {"object": obj}}
    return stripe.Event.construct_from(payload, "sk_test")


def _no_email(event: OutboundEvent) -> None:
    assert "@" not in str(event.payload)
    assert not any("email" in key for key in event.payload)


def _no_attendee_data(event: OutboundEvent) -> None:
    """The type carries no name, no user id and no registration time (#1683)."""
    for key in ("attendee_name", "user_id", "registered_at"):
        assert key not in event.payload


@pytest.fixture
def pending_payment(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
) -> Payment:
    ticket = ticket_factory(tier=tier_factory(name="Early"), status=Ticket.TicketStatus.PENDING)
    return payment_factory(
        ticket,
        status=Payment.PaymentStatus.PENDING,
        stripe_session_id="cs_org_1",
        stripe_payment_intent_id=None,
        amount=Decimal("40.00"),
    )


def _session_event(event_type: str, event_id: str, session_id: str = "cs_org_1") -> stripe.Event:
    session = {"id": session_id, "payment_status": "paid", "payment_intent": f"pi_{session_id}", "mode": "payment"}
    return _stripe_event(event_type, session, event_id)


# --- ticket.sold -----------------------------------------------------------------------------------------------


def _database_error(*args: t.Any, **kwargs: t.Any) -> None:
    """Fail inside the database, as a broken outbox insert would: Postgres aborts the transaction.

    Only the savepoint around the emit keeps the caller's later queries working.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 / 0")


class TestTicketSold:
    def test_online_success_emits_once_and_replays_add_nothing(self, pending_payment: Payment) -> None:
        handle_event(_session_event("checkout.session.completed", "evt_a"))
        handle_event(_session_event("checkout.session.completed", "evt_a"))  # Stripe redelivery
        handle_event(_session_event("checkout.session.async_payment_succeeded", "evt_b"))  # the second event id

        (sold,) = _events("ticket.sold")
        ticket = pending_payment.ticket
        assert sold.organization_id == ticket.event.organization_id
        assert sold.dedup_key == f"ticket.sold:{ticket.id}"
        payload = sold.payload
        assert payload["source"] == "online"
        assert payload["quantity"] == 1
        assert payload["places"] == 1
        assert Decimal(str(payload["total"])) == Decimal("40.00")
        assert payload["currency"] == "EUR"
        assert payload["lines"] == [{"tier": "Early", "quantity": 1, "amount": mock.ANY}]
        assert payload["event"]["name"] == ticket.event.name
        assert payload["user_id"] == str(ticket.user_id)
        assert payload["dashboard_url"].endswith(
            f"/org/{ticket.event.organization.slug}/admin/events/{ticket.event_id}/tickets"
        )
        _no_email(sold)

    def test_one_event_for_a_whole_cart(
        self,
        pending_payment: Payment,
        ticket_factory: t.Callable[..., Ticket],
        payment_factory: t.Callable[..., Payment],
    ) -> None:
        second = ticket_factory(tier=pending_payment.ticket.tier, status=Ticket.TicketStatus.PENDING)
        payment_factory(
            second,
            status=Payment.PaymentStatus.PENDING,
            stripe_session_id="cs_org_1",
            stripe_payment_intent_id=None,
            amount=Decimal("40.00"),
        )

        handle_event(_session_event("checkout.session.completed", "evt_cart"))

        (sold,) = _events("ticket.sold")
        assert sold.payload["quantity"] == 2
        assert Decimal(str(sold.payload["total"])) == Decimal("80.00")
        assert sold.dedup_key == f"ticket.sold:{min(str(pending_payment.ticket_id), str(second.id))}"

    def test_a_failing_emit_does_not_roll_back_the_payment(self, pending_payment: Payment) -> None:
        with mock.patch("webhooks.service.org_events.emit", side_effect=_database_error):
            handle_event(_session_event("checkout.session.completed", "evt_boom"))

        pending_payment.refresh_from_db()
        assert pending_payment.status == Payment.PaymentStatus.SUCCEEDED
        pending_payment.ticket.refresh_from_db()
        assert pending_payment.ticket.status == Ticket.TicketStatus.ACTIVE
        assert _events("ticket.sold") == []

    def test_nothing_when_org_events_are_off(self, pending_payment: Payment, settings: t.Any) -> None:
        settings.WEBHOOKS_ORG_ENABLED = False
        with mock.patch("webhooks.service.org_events.SiteSettings.get_solo") as solo:
            handle_event(_session_event("checkout.session.completed", "evt_off"))
        assert _events("ticket.sold") == []
        solo.assert_not_called()

    def test_nothing_when_suppressed(self, pending_payment: Payment) -> None:
        with suppress_outbound_events():
            handle_event(_session_event("checkout.session.completed", "evt_sup"))
        assert _events("ticket.sold") == []

    def test_the_name_is_not_in_the_envelope_without_the_opt_in(self, pending_payment: Payment) -> None:
        handle_event(_session_event("checkout.session.completed", "evt_env"))
        (sold,) = _events("ticket.sold")
        assert sold.payload["attendee_name"]  # stored
        destination = Destination(
            scope=Destination.Scope.ORGANIZATION, organization=sold.organization, provider="discord", include_pii=True
        )
        data = build_envelope(sold, destination)["data"]
        assert "attendee_name" not in data
        assert "user_id" not in data
        assert "registered_at" not in data

    def test_a_guest_name_typed_by_the_buyer_is_never_sent(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        ticket = ticket_factory(tier=tier_factory(), guest_name="Typed By Buyer")
        org_events.emit_tickets_sold([ticket], "free")
        org_events.emit_ticket_cancelled(ticket, "user")
        for type_ in ("ticket.sold", "ticket.cancelled"):
            (event,) = _events(type_)
            assert "Typed By Buyer" not in str(event.payload)
            assert event.payload["attendee_name"] == ticket.user.get_display_name()

    def test_a_group_ticket_cancellation_carries_the_group_size(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        lead = ticket_factory(tier=tier_factory())
        Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
        lead.refresh_from_db()
        ticket_factory(tier=lead.tier, group_id=lead.pk)
        ticket_factory(tier=lead.tier, group_id=lead.pk)
        single = ticket_factory(tier=lead.tier)
        for ticket in (lead, single):
            org_events.emit_ticket_cancelled(ticket, "user")
        events = _events("ticket.cancelled")
        assert [e.payload["group_size"] for e in events] == [3, None]
        assert all("group_id" not in e.payload for e in events)

    def test_a_group_sale_counts_one_ticket_and_the_places_it_admits(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        """A group is one ticket (``quantity``, ``lines``) admitting N people (``places``); companions are dropped."""
        tier = tier_factory(price=Decimal("30.00"))
        lead = ticket_factory(tier=tier, price_paid=Decimal("30.00"))
        Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
        lead.refresh_from_db()
        companions = [ticket_factory(tier=tier, group_id=lead.pk, price_paid=Decimal("0.00")) for _ in range(2)]
        single = ticket_factory(tier=tier, price_paid=Decimal("30.00"))

        org_events.emit_tickets_sold([lead, *companions, single], "box_office")

        (sold,) = _events("ticket.sold")
        assert sold.payload["quantity"] == 2
        assert sold.payload["places"] == 4
        assert sold.payload["lines"] == [{"tier": tier.name, "quantity": 2, "amount": mock.ANY}]
        assert Decimal(str(sold.payload["total"])) == Decimal("60.00")
        assert sold.dedup_key == f"ticket.sold:{min(str(tk.id) for tk in (lead, *companions, single))}"

    def test_was_sold_finds_the_sale_from_any_group_member(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        lead = ticket_factory(tier=tier_factory())
        Ticket.objects.filter(pk=lead.pk).update(group_id=lead.pk)
        lead.refresh_from_db()
        companion = ticket_factory(tier=lead.tier, group_id=lead.pk)

        org_events.emit_tickets_sold([lead, companion], "free")

        assert org_events.was_sold(lead)
        assert org_events.was_sold(companion)

    def test_was_sold_finds_a_group_sale_keyed_by_a_companion_in_a_mixed_cart(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        """Ids ordered companion < single < lead: the sale key must still lead back to the group (#1770)."""
        tier = tier_factory()
        lead_id = uuid.UUID("00000000-0000-0000-0000-000000000003")
        lead = ticket_factory(tier=tier, id=lead_id, group_id=lead_id)
        companion = ticket_factory(tier=tier, id=uuid.UUID("00000000-0000-0000-0000-000000000001"), group_id=lead_id)
        single = ticket_factory(tier=tier, id=uuid.UUID("00000000-0000-0000-0000-000000000002"))

        org_events.emit_tickets_sold([lead, companion, single], "free")

        assert org_events.was_sold(lead)
        # The known limit, the same before the group-ticket redesign: the key is one row of the cart, so a ticket
        # outside that row's group reads as not sold. #1904 tracks a per-ticket record.
        assert not org_events.was_sold(single)

    def test_an_email_shaped_name_is_dropped(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        ticket = ticket_factory(tier=tier_factory(), guest_name="someone@example.com")
        org_events.emit_tickets_sold([ticket], "box_office")
        (sold,) = _events("ticket.sold")
        assert sold.payload["attendee_name"] in (None, ticket.user.get_display_name())
        _no_email(sold)

    def test_a_series_pass_ticket_is_skipped(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        event: Event,
        event_series: EventSeries,
    ) -> None:
        series_pass = _make_pass(event.organization, event_series, TicketTier.PaymentMethod.FREE, "sk")
        held = HeldSeriesPass.objects.create(
            series_pass=series_pass, user=ticket_factory(tier=tier_factory()).user, price_paid=Decimal("0")
        )
        ticket = ticket_factory(tier=tier_factory(), held_pass=held)
        org_events.emit_tickets_sold([ticket], "free")
        assert _events("ticket.sold") == []

    def test_a_free_checkout_emits_one_event_for_the_cart(self, event: Event, member_user: RevelUser) -> None:
        from events.schema import TicketPurchaseItem

        tier = TicketTier.objects.create(
            event=event, name="Free", price=Decimal("0.00"), payment_method=TicketTier.PaymentMethod.FREE
        )
        event.max_tickets_per_user = 5
        event.save(update_fields=["max_tickets_per_user"])

        tickets = BatchTicketService(event, tier, member_user).create_batch(
            [TicketPurchaseItem(guest_name="A"), TicketPurchaseItem(guest_name="B")]
        )

        (sold,) = _events("ticket.sold")
        assert sold.payload["source"] == "free"
        assert sold.payload["quantity"] == 2
        assert Decimal(str(sold.payload["total"])) == 0
        assert sold.dedup_key == f"ticket.sold:{min(str(tk.id) for tk in tickets)}"  # type: ignore[union-attr]

    def test_an_at_the_door_checkout_emits_because_the_tickets_are_active(
        self, event: Event, member_user: RevelUser
    ) -> None:
        from events.schema import TicketPurchaseItem

        tier = TicketTier.objects.create(
            event=event, name="Door", price=Decimal("10.00"), payment_method=TicketTier.PaymentMethod.AT_THE_DOOR
        )

        BatchTicketService(event, tier, member_user).create_batch([TicketPurchaseItem(guest_name="A")])

        (sold,) = _events("ticket.sold")
        assert sold.payload["source"] == "at_the_door"
        assert sold.payload["quantity"] == 1

    def test_helpers_run_no_query_while_the_flag_is_off(
        self,
        settings: t.Any,
        django_assert_num_queries: t.Any,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
    ) -> None:
        ticket = Ticket.objects.get(pk=ticket_factory(tier=tier_factory()).pk)  # relations not loaded
        settings.WEBHOOKS_ORG_ENABLED = False
        with django_assert_num_queries(0):
            org_events.emit_tickets_sold([ticket], "free")
            org_events.emit_tickets_sold([ticket])  # no source: the tier is not read while the flag is off
            org_events.emit_ticket_cancelled(ticket, "user")

    def test_offline_confirm_emits_but_the_reservation_does_not(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)
        assert _events("ticket.sold") == []

        ticket_service.confirm_ticket_payment(ticket)

        (sold,) = _events("ticket.sold")
        assert sold.payload["source"] == "offline"
        assert Decimal(str(sold.payload["total"])) == Decimal("15.00")

    def test_confirming_an_at_the_door_ticket_names_the_source_at_the_door(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier]
    ) -> None:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.AT_THE_DOOR, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)

        ticket_service.confirm_ticket_payment(ticket)

        (sold,) = _events("ticket.sold")
        assert sold.payload["source"] == "at_the_door"

    def test_checking_in_a_pending_offline_ticket_emits_the_sale_once(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        from events.service import check_in_service

        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)

        check_in_service.check_in_ticket(ticket.event, ticket.id, organization_owner_user)

        (sold,) = _events("ticket.sold")
        assert sold.dedup_key == f"ticket.sold:{ticket.id}"
        assert sold.payload["source"] == "offline"

    def test_checking_in_an_active_ticket_emits_no_sale(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        from events.service import check_in_service

        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.ACTIVE)

        check_in_service.check_in_ticket(ticket.event, ticket.id, organization_owner_user)

        assert _events("ticket.sold") == []

    def test_the_box_office_emits_a_sale_and_a_comp(
        self, event: Event, member_user: RevelUser, django_user_model: t.Any
    ) -> None:
        from events.models import Venue, VenueSeat, VenueSector
        from events.service.seating import box_office

        venue = Venue.objects.create(organization=event.organization, name="Hall")
        sector = VenueSector.objects.create(venue=venue, name="Stalls")
        seats = [
            VenueSeat.objects.create(sector=sector, label=f"A{i}", row_label="A", number=i, adjacency_index=i - 1)
            for i in range(1, 3)
        ]
        event.venue = venue
        event.max_tickets_per_user = None
        event.save(update_fields=["venue", "max_tickets_per_user"])
        tier = TicketTier.objects.create(event=event, name="Stalls", price=Decimal("25.00"))

        box_office.sell(
            event, tier, seat_id=seats[0].id, payment_method=TicketTier.PaymentMethod.AT_THE_DOOR, recipient=member_user
        )
        box_office.sell(
            event, tier, seat_id=seats[1].id, payment_method=TicketTier.PaymentMethod.FREE, recipient=member_user
        )

        assert sorted(e.payload["source"] for e in _events("ticket.sold")) == ["box_office", "comp"]

    def test_a_box_office_ticket_never_names_an_unknown_holder(
        self, event: Event, member_user: RevelUser, django_user_model: t.Any
    ) -> None:
        """Staff gave only an email: the account's own name stays out of every event of that ticket (ADR-0020)."""
        from events.models import OrganizationMember, Venue, VenueSeat, VenueSector
        from events.service.seating import box_office

        OrganizationMember.objects.create(organization=event.organization, user=member_user)  # a known holder
        stranger = django_user_model.objects.create_user(
            username="stranger@example.com", email="stranger@example.com", first_name="Real", last_name="Name"
        )
        venue = Venue.objects.create(organization=event.organization, name="Hall")
        sector = VenueSector.objects.create(venue=venue, name="Stalls")
        seats = [
            VenueSeat.objects.create(sector=sector, label=f"A{i}", row_label="A", number=i, adjacency_index=i - 1)
            for i in range(1, 3)
        ]
        event.venue = venue
        event.save(update_fields=["venue"])
        tier = TicketTier.objects.create(
            event=event, name="Stalls", price=Decimal("0"), payment_method=TicketTier.PaymentMethod.OFFLINE
        )

        unknown = box_office.sell(
            event, tier, seat_id=seats[0].id, payment_method=TicketTier.PaymentMethod.FREE, recipient=stranger
        )
        box_office.sell(
            event, tier, seat_id=seats[1].id, payment_method=TicketTier.PaymentMethod.FREE, recipient=member_user
        )
        ticket_service.cancel_offline_ticket(unknown, cancelled_by=event.organization.owner)

        by_user = {e.payload["user_id"]: e for e in _events("ticket.sold")}
        assert by_user[str(stranger.id)].payload["attendee_name"] is None
        assert by_user[str(member_user.id)].payload["attendee_name"] == member_user.get_display_name()
        (cancelled,) = _events("ticket.cancelled")
        assert cancelled.payload["attendee_name"] is None


# --- ticket.cancelled ------------------------------------------------------------------------------------------


class TestTicketCancelled:
    def _offline_ticket(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier], **kwargs: t.Any
    ) -> Ticket:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        return ticket_factory(tier=tier, **kwargs)

    def test_the_organizer_cancelling_emits_once(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        ticket = self._offline_ticket(ticket_factory, tier_factory)

        ticket_service.cancel_offline_ticket(ticket, cancelled_by=organization_owner_user, reason="x")

        (cancelled,) = _events("ticket.cancelled")
        assert cancelled.dedup_key == f"ticket.cancelled:{ticket.id}"
        assert cancelled.payload["source"] == "organizer"
        assert cancelled.payload["dashboard_url"].endswith(f"/admin/events/{ticket.event_id}/tickets")
        _no_email(cancelled)

    def test_the_user_cancelling_emits_with_source_user(
        self, ticket_factory: t.Callable[..., Ticket], tier_factory: t.Callable[..., TicketTier], event: Event
    ) -> None:
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.FREE, price=Decimal("0"), allow_user_cancellation=True
        )
        ticket = ticket_factory(tier=tier)

        cancellation_service.cancel_ticket_by_user(ticket, ticket.user, reason="moved", now=timezone.now())

        (cancelled,) = _events("ticket.cancelled")
        assert cancelled.payload["source"] == "user"
        assert cancelled.payload["refund_amount"] is None

    def test_cancelling_a_never_paid_pending_ticket_emits_nothing(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
        event: Event,
    ) -> None:
        """No ticket.sold was ever sent for a PENDING reservation, so no ticket.cancelled follows."""
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"), allow_user_cancellation=True
        )
        by_organizer = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)
        by_user = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)

        ticket_service.cancel_offline_ticket(by_organizer, cancelled_by=organization_owner_user)
        cancellation_service.cancel_ticket_by_user(by_user, by_user.user, reason="moved", now=timezone.now())

        assert Ticket.objects.filter(status=Ticket.TicketStatus.CANCELLED).count() == 2
        assert _events("ticket.cancelled") == []

    @pytest.mark.parametrize("by_organizer", [True, False])
    def test_cancelling_a_ticket_that_was_confirmed_then_unconfirmed_still_emits(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
        event: Event,
        by_organizer: bool,
    ) -> None:
        """The ticket.sold went out on confirm, so the cancel of the un-confirmed (PENDING) ticket must follow."""
        event.start = timezone.now() + timedelta(hours=72)
        event.end = event.start + timedelta(hours=1)
        event.save(update_fields=["start", "end"])
        tier = tier_factory(
            payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"), allow_user_cancellation=True
        )
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)

        ticket_service.confirm_ticket_payment(ticket)
        ticket = ticket_service.unconfirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=ticket.pk))
        assert ticket.status == Ticket.TicketStatus.PENDING
        if by_organizer:
            ticket_service.cancel_offline_ticket(ticket, cancelled_by=organization_owner_user)
        else:
            cancellation_service.cancel_ticket_by_user(ticket, ticket.user, reason="moved", now=timezone.now())

        assert len(_events("ticket.sold")) == 1
        assert len(_events("ticket.cancelled")) == 1

    def test_an_online_refund_cancel_by_the_organizer_carries_the_refund(self, paid: Payment) -> None:
        from events.service import refund_service

        organizer = paid.ticket.event.organization.owner
        with mock.patch("stripe.Refund.create") as create:
            create.return_value.id = "re_admin"
            refund_service.admin_cancel_ticket(
                paid.ticket, cancelled_by=organizer, reason="x", refund_amount=Decimal("40.00")
            )

        (cancelled,) = _events("ticket.cancelled")
        assert Decimal(str(cancelled.payload["refund_amount"])) == Decimal("40.00")
        assert cancelled.payload["currency"] == paid.currency

    def test_a_pending_online_payment_that_is_cancelled_by_stripe_emits_nothing(self, pending_payment: Payment) -> None:
        Payment.objects.filter(pk=pending_payment.pk).update(stripe_payment_intent_id="pi_gone")
        handle_event(_stripe_event("payment_intent.canceled", {"id": "pi_gone"}, "evt_pi"))
        assert _events("ticket.cancelled") == []

    def test_a_second_cancel_adds_nothing(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        ticket = self._offline_ticket(ticket_factory, tier_factory)
        ticket_service.cancel_offline_ticket(ticket, cancelled_by=organization_owner_user)
        org_events.emit_ticket_cancelled(ticket, "organizer")
        assert len(_events("ticket.cancelled")) == 1


# --- ticket.refunded -------------------------------------------------------------------------------------------


@pytest.fixture
def paid(
    ticket_factory: t.Callable[..., Ticket],
    payment_factory: t.Callable[..., Payment],
    tier_factory: t.Callable[..., TicketTier],
) -> Payment:
    ticket = ticket_factory(tier=tier_factory(name="Paid"))
    return payment_factory(ticket, stripe_payment_intent_id="pi_ref", amount=Decimal("40.00"))


def _charge_refunded(event_id: str, amount: int, refund_id: str = "re_1", status: str = "succeeded") -> stripe.Event:
    refund = {
        "object": "refund",
        "id": refund_id,
        "amount": amount,
        "payment_intent": "pi_ref",
        "charge": "ch_1",
        "metadata": {},
        "status": status,
    }
    charge = {"id": "ch_1", "payment_intent": "pi_ref", "refunds": {"data": [refund]}}
    return _stripe_event("charge.refunded", charge, event_id)


@pytest.fixture(autouse=True)
def _credit_note_off() -> t.Iterator[None]:
    from events.tasks import generate_attendee_credit_note_task

    with mock.patch.object(generate_attendee_credit_note_task, "delay"):
        yield


class TestTicketRefunded:
    def test_a_full_refund_emits_once_across_events(self, paid: Payment) -> None:
        handle_event(_charge_refunded("evt_r1", 4000))
        handle_event(_charge_refunded("evt_r1", 4000))  # redelivery
        refund = {**_charge_refunded("x", 4000)["data"]["object"]["refunds"]["data"][0]}
        handle_event(_stripe_event("refund.updated", refund, "evt_r2"))  # the second event id for the same refund

        (event,) = _events("ticket.refunded")
        row = Refund.objects.get(payment=paid)
        assert event.dedup_key == f"ticket.refunded:{row.id}"
        assert Decimal(str(event.payload["amount"])) == Decimal("40.00")
        assert event.payload["partial"] is False
        assert event.payload["tier"] == "Paid"
        _no_email(event)

    def test_a_partial_refund_is_marked_partial(self, paid: Payment) -> None:
        handle_event(_charge_refunded("evt_p", 1500))
        (event,) = _events("ticket.refunded")
        assert event.payload["partial"] is True
        assert Decimal(str(event.payload["amount"])) == Decimal("15.00")

    @pytest.mark.parametrize(
        ("source", "expected"),
        [(Refund.Source.EVENT_CANCELLATION, 0), (Refund.Source.ORGANIZER_API, 1)],
    )
    def test_the_event_cancellation_sweep_sends_no_ticket_refunded(
        self, paid: Payment, source: str, expected: int
    ) -> None:
        """The summary counts the sweep's refunds. A normal refund still sends one event."""
        Refund.objects.create(
            payment=paid,
            amount=Decimal("40.00"),
            currency=paid.currency,
            status=Refund.RefundStatus.PENDING,
            source=source,
            stripe_refund_id="re_1",
        )

        handle_event(_charge_refunded("evt_sweep", 4000))

        assert Refund.objects.get(payment=paid).status == Refund.RefundStatus.SUCCEEDED
        assert len(_events("ticket.refunded")) == expected

    def test_a_pending_refund_emits_nothing_until_it_succeeds(self, paid: Payment) -> None:
        handle_event(_charge_refunded("evt_pend", 4000, status="pending"))
        assert _events("ticket.refunded") == []
        refund = _charge_refunded("x", 4000)["data"]["object"]["refunds"]["data"][0]
        handle_event(_stripe_event("refund.updated", dict(refund), "evt_done"))
        assert len(_events("ticket.refunded")) == 1

    def test_a_failing_emit_does_not_stop_the_refund(self, paid: Payment) -> None:
        with mock.patch("webhooks.service.org_events.emit", side_effect=_database_error):
            handle_event(_charge_refunded("evt_boom", 4000))
        paid.refresh_from_db()
        assert paid.status == Payment.PaymentStatus.REFUNDED
        assert Refund.objects.get(payment=paid).status == Refund.RefundStatus.SUCCEEDED
        assert _events("ticket.refunded") == []

    def test_an_offline_refund_emits_once(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        """An offline ticket has no Payment row. The refund still emits, with the recorded amount."""
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.ACTIVE)
        assert not Payment.objects.filter(ticket=ticket).exists()

        ticket_service.mark_offline_ticket_refunded(ticket, cancelled_by=organization_owner_user)

        (event,) = _events("ticket.refunded")
        assert event.dedup_key == f"ticket.refunded:offline:{ticket.id}"
        assert event.payload["partial"] is False
        assert Decimal(str(event.payload["amount"])) == Decimal("15.00")
        assert len(_events("ticket.cancelled")) == 1

    def test_a_failing_amount_lookup_does_not_stop_the_offline_refund(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.ACTIVE)

        with mock.patch("webhooks.service.org_events._ticket_amounts", side_effect=_database_error):
            ticket_service.mark_offline_ticket_refunded(ticket, cancelled_by=organization_owner_user)

        ticket.refresh_from_db()
        assert ticket.status == Ticket.TicketStatus.CANCELLED
        assert _events("ticket.refunded") == []

    def test_a_partial_offline_refund_is_marked_partial(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.ACTIVE)

        ticket_service.mark_offline_ticket_refunded(
            ticket, cancelled_by=organization_owner_user, refund_amount=Decimal("5.00")
        )

        (event,) = _events("ticket.refunded")
        assert event.payload["partial"] is True

    def test_an_offline_cancel_without_a_refund_emits_no_refund(
        self,
        ticket_factory: t.Callable[..., Ticket],
        tier_factory: t.Callable[..., TicketTier],
        organization_owner_user: RevelUser,
    ) -> None:
        tier = tier_factory(payment_method=TicketTier.PaymentMethod.OFFLINE, price=Decimal("15.00"))
        ticket = ticket_factory(tier=tier, status=Ticket.TicketStatus.PENDING)  # never paid

        ticket_service.mark_offline_ticket_refunded(ticket, cancelled_by=organization_owner_user)

        assert _events("ticket.refunded") == []

    def test_a_series_pass_payment_is_skipped(self, paid: Payment, event: Event, event_series: EventSeries) -> None:
        series_pass = _make_pass(event.organization, event_series, TicketTier.PaymentMethod.ONLINE, "rf")
        held = HeldSeriesPass.objects.create(series_pass=series_pass, user=paid.user, price_paid=Decimal("20"))
        Ticket.objects.filter(pk=paid.ticket_id).update(held_pass=held)
        handle_event(_charge_refunded("evt_sp", 4000))
        assert _events("ticket.refunded") == []


# --- payment.disputed ------------------------------------------------------------------------------------------


class TestPaymentDisputed:
    def _dispute(self, status: str = "needs_response") -> dict[str, t.Any]:
        return {
            "id": "dp_1",
            "object": "dispute",
            "amount": 4000,
            "currency": "eur",
            "charge": "ch_1",
            "payment_intent": "pi_ref",
            "reason": "fraudulent",
            "status": status,
            "evidence_details": {"due_by": 1_800_000_000},
        }

    def test_opened_and_closed_each_emit_once(self, paid: Payment) -> None:
        for n in range(2):
            handle_event(_stripe_event("charge.dispute.created", self._dispute(), f"evt_d{n}"))
        handle_event(_stripe_event("charge.dispute.closed", self._dispute("lost"), "evt_dc"))

        events = {e.dedup_key: e for e in _events("payment.disputed")}
        assert set(events) == {"payment.disputed:dp_1:opened", "payment.disputed:dp_1:closed"}
        opened = events["payment.disputed:dp_1:opened"]
        assert opened.payload["phase"] == "opened"
        assert opened.payload["event"] is None
        assert "attendee_name" not in opened.payload
        assert opened.payload["dashboard_url"].endswith("/admin/financials")

    def test_a_stale_closed_event_for_an_open_dispute_emits_nothing(self, paid: Payment) -> None:
        handle_event(_stripe_event("charge.dispute.created", self._dispute(), "evt_s1"))
        handle_event(_stripe_event("charge.dispute.closed", self._dispute("warning_closed"), "evt_s2"))

        assert {e.dedup_key for e in _events("payment.disputed")} == {"payment.disputed:dp_1:opened"}

    def test_an_inquiry_that_becomes_a_dispute_emits_an_escalation(self, paid: Payment) -> None:
        """The inquiry sends ``opened``. The full dispute has its own key, so the dedup does not drop it."""
        handle_event(_stripe_event("charge.dispute.created", self._dispute("warning_needs_response"), "evt_i1"))
        handle_event(_stripe_event("charge.dispute.updated", self._dispute("needs_response"), "evt_i2"))
        handle_event(_stripe_event("charge.dispute.updated", self._dispute("needs_response"), "evt_i3"))

        events = {e.dedup_key: e for e in _events("payment.disputed")}
        assert set(events) == {"payment.disputed:dp_1:opened", "payment.disputed:dp_1:escalated"}
        assert events["payment.disputed:dp_1:escalated"].payload["phase"] == "escalated"

    def test_a_dispute_without_an_organization_emits_nothing(self) -> None:
        dispute_obj = {**self._dispute(), "payment_intent": "pi_unknown"}
        handle_event(_stripe_event("charge.dispute.created", dispute_obj, "evt_nodp"))
        assert _events("payment.disputed") == []


# --- series_pass.sold ------------------------------------------------------------------------------------------


class TestSeriesPassSold:
    def test_a_free_pass_emits_once(self, event: Event, member_user: RevelUser, event_series: EventSeries) -> None:
        from events.service.series_pass_purchase import SeriesPassPurchaseService

        series_pass = _make_pass(event.organization, event_series, TicketTier.PaymentMethod.FREE, "fr")

        held = SeriesPassPurchaseService(series_pass, member_user).purchase()

        (sold,) = _events("series_pass.sold")
        assert sold.dedup_key == f"series_pass.sold:{held.id}"  # type: ignore[union-attr]
        assert sold.payload["pass_name"] == series_pass.name
        assert sold.payload["ticket_count"] == 2
        _no_attendee_data(sold)
        assert sold.payload["dashboard_url"].endswith("/admin/event-series")
        assert _events("ticket.sold") == []
        _no_email(sold)

    def test_an_online_pass_emits_when_the_session_completes(
        self, event: Event, member_user: RevelUser, event_series: EventSeries
    ) -> None:
        from events.tests.test_series_pass.test_backfill import _purchase_online

        organization = event.organization
        organization.stripe_account_id = "acct_test123"
        organization.stripe_charges_enabled = True
        organization.stripe_details_submitted = True
        organization.save()
        series_pass = _make_pass(event.organization, event_series, TicketTier.PaymentMethod.ONLINE, "on")
        held = _purchase_online(series_pass, member_user, "cs_sp_1")
        assert _events("series_pass.sold") == []

        handler_event = _completed_checkout_event("cs_sp_1")
        StripeEventHandler(handler_event).handle_checkout_session_completed(handler_event)
        handler_event = _completed_checkout_event("cs_sp_1")
        StripeEventHandler(handler_event).handle_checkout_session_completed(handler_event)

        (sold,) = _events("series_pass.sold")
        assert sold.dedup_key == f"series_pass.sold:{held.id}"
        assert _events("ticket.sold") == []

    def test_an_offline_pass_emits_on_confirmation_not_on_purchase(
        self, event: Event, member_user: RevelUser, event_series: EventSeries
    ) -> None:
        from events.service.series_pass_holder_service import confirm_held_pass_payment
        from events.service.series_pass_purchase import SeriesPassPurchaseService

        series_pass = _make_pass(event.organization, event_series, TicketTier.PaymentMethod.OFFLINE, "of")
        held = SeriesPassPurchaseService(series_pass, member_user).purchase()
        assert _events("series_pass.sold") == []

        confirm_held_pass_payment(held)  # type: ignore[arg-type]

        assert len(_events("series_pass.sold")) == 1


# --- rsvp.updated ----------------------------------------------------------------------------------------------


@pytest.fixture
def rsvp_event(event: Event) -> Event:
    event.requires_ticket = False
    event.save(update_fields=["requires_ticket"])
    return event


class TestRsvpUpdated:
    def test_a_new_rsvp_and_a_change_emit_but_the_same_status_does_not(
        self, rsvp_event: Event, public_user: RevelUser
    ) -> None:
        manager = EventManager(public_user, rsvp_event)

        manager.rsvp(EventRSVP.RsvpStatus.YES)
        manager.rsvp(EventRSVP.RsvpStatus.YES)  # same status
        manager.rsvp(EventRSVP.RsvpStatus.NO)

        events = _events("rsvp.updated")
        assert [e.payload["status"] for e in events] == ["yes", "no"]
        assert events[0].payload["previous_status"] is None
        assert events[1].payload["previous_status"] == "yes"
        assert events[0].payload["dashboard_url"].endswith(f"/admin/events/{rsvp_event.id}/attendees")
        _no_email(events[0])

    def test_staff_create_update_and_delete(
        self, rsvp_event: Event, public_user: RevelUser, organization_owner_user: RevelUser
    ) -> None:
        from events.schema import RSVPUpdateSchema

        rsvp = rsvp_admin_service.upsert_rsvp(rsvp_event, public_user, "yes", "")
        rsvp_admin_service.upsert_rsvp(rsvp_event, public_user, "yes", "a note")  # note only
        rsvp_admin_service.update_rsvp(rsvp, RSVPUpdateSchema(status=EventRSVP.RsvpStatus.MAYBE))
        rsvp.refresh_from_db()
        rsvp_admin_service.delete_rsvp(rsvp)

        assert [e.payload["status"] for e in _events("rsvp.updated")] == ["yes", "maybe", "deleted"]
        assert not EventRSVP.objects.filter(event=rsvp_event, user=public_user).exists()


# --- membership.request_created, contact_message.received ------------------------------------------------------


class TestMembershipRequestCreated:
    def test_a_tierless_request_emits_once(self, organization: Organization, public_user: RevelUser) -> None:
        request = create_membership_request(organization, public_user, "please let me in")

        (event,) = _events("membership.request_created")
        assert event.dedup_key == f"membership.request_created:{request.id}"
        assert event.payload["tier"] is None
        assert "please" not in str(event.payload)
        _no_attendee_data(event)
        assert event.payload["dashboard_url"].endswith("/admin/members/requests")
        _no_email(event)

    def test_apply_emits_only_when_the_row_is_new(self, organization: Organization, public_user: RevelUser) -> None:
        from events.models import MembershipTier

        tier = MembershipTier.objects.get(organization=organization, name="General membership")
        kwargs: dict[str, t.Any] = {
            "user": public_user,
            "organization": organization,
            "tier": tier,
            "notes": None,
            "questionnaire_submission_id": None,
        }

        apply_for_membership(**kwargs)
        apply_for_membership(**kwargs)  # re-POST of the pending row

        (event,) = _events("membership.request_created")
        assert event.payload["tier"] == "General membership"
        assert OrganizationMembershipRequest.objects.filter(user=public_user).count() == 1


class TestContactMessageReceived:
    def test_the_payload_holds_no_subject_or_body(self, organization: Organization, public_user: RevelUser) -> None:
        Organization.objects.filter(pk=organization.pk).update(contact_method=Organization.ContactMethod.FORM)
        organization.refresh_from_db()

        message = create_contact_message(organization, public_user, subject="Secret subject", message="Secret body")

        (event,) = _events("contact_message.received")
        assert event.dedup_key == f"contact_message.received:{message.id}"
        _no_attendee_data(event)
        assert "Secret" not in str(event.payload)
        assert event.payload["dashboard_url"].endswith(f"/org/{organization.slug}/admin")
        _no_email(event)
        assert OrganizationContactMessage.objects.count() == 1


def test_a_destination_for_only_the_three_nameless_types_does_not_show_the_notice(
    organization: Organization, settings: t.Any
) -> None:
    from webhooks.service.attendee_names import organization_shares_attendee_names
    from webhooks.tests.helpers import make_destination

    settings.WEBHOOKS_ATTENDEE_NAMES_NOTICE_SINCE = timezone.now() - timedelta(days=1)
    dest = make_destination(
        scope=Destination.Scope.ORGANIZATION,
        organization=organization,
        event_types=["contact_message.received", "membership.request_created", "series_pass.sold"],
        include_pii=True,
        attendee_names_enabled_at=timezone.now(),
        attendee_names_terms_version=settings.WEBHOOKS_ATTENDEE_NAMES_TERMS_VERSION,
    )
    assert organization_shares_attendee_names(organization.id) is False
    Destination.objects.filter(pk=dest.pk).update(event_types=["rsvp.updated"])
    assert organization_shares_attendee_names(organization.id) is True


def test_a_failing_emit_log_line_holds_no_exception_text(rendered_log: io.StringIO) -> None:
    typed = "TYPEDSENTINEL"

    def failing_build() -> t.Any:
        raise ValueError(typed)

    org_events._safe_emit("ticket.sold", t.cast(Organization, None), failing_build, "key-1", event_id="e1")

    line = json.loads(rendered_log.getvalue())
    assert typed not in rendered_log.getvalue()
    assert line["event"] == "org_event_emit_failed"
    assert (line["type"], line["dedup_key"], line["event_id"]) == ("ticket.sold", "key-1", "e1")
    assert line["error"] == "ValueError"
    assert "failing_build" in line["exception"]
