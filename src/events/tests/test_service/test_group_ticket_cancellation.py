"""Group tickets (#1770): cancel, refund, offline confirm and expiry act on the whole group, money on the lead."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.http import Http404
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, Payment, Refund, Ticket, TicketTier
from events.models.ticket import CancellationBlockReason, CancellationSource
from events.service import refund_service, ticket_group, ticket_service
from events.service.cancellation_service import (
    CancellationBlocked,
    CancellationNotOwner,
    build_cancellation_preview,
    cancel_ticket_by_user,
    quote_cancellation,
)
from events.service.offline_payment_state import is_offline_paid
from events.service.stripe_webhooks import StripeEventHandler
from events.tasks.payments import cleanup_expired_payments
from events.tasks.refunds import refund_one_cancelled_event_ticket
from events.tests.test_series_pass.test_backfill import _completed_checkout_event
from events.tests.test_service.group_ticket_helpers import (
    PRICE,
    buy_group,
    lead_and_companions,
    make_event,
    make_tier,
    statuses,
)

pytestmark = pytest.mark.django_db

CANCELLED = Ticket.TicketStatus.CANCELLED
ZERO = Decimal("0.00")


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


@pytest.fixture
def online_group(event: Event, member_user: RevelUser) -> list[Ticket]:
    return buy_group(event, make_tier(event, TicketTier.PaymentMethod.ONLINE), member_user)


def _full(ticket: Ticket) -> Ticket:
    return Ticket.objects.full().prefetch_related("payment__refunds").get(pk=ticket.pk)


def _tier_sold(ticket: Ticket) -> int:
    return TicketTier.objects.get(pk=ticket.tier_id).quantity_sold


def test_a_split_group_never_cancels_another_users_lead(online_group: list[Ticket], nonmember_user: RevelUser) -> None:
    """One owner per group: a companion moved to another user must not cancel (and refund) the buyer's group."""
    lead, companions = lead_and_companions(online_group)
    Ticket.objects.filter(pk=companions[0].pk).update(user=nonmember_user)

    with pytest.raises(CancellationNotOwner):
        cancel_ticket_by_user(_full(companions[0]), nonmember_user, reason="x", now=timezone.now())

    assert CANCELLED not in statuses(online_group)


class TestUserCancelOnline:
    @pytest.mark.parametrize("via_companion", [False, True])
    def test_cancels_every_member_and_refunds_the_lead_once(
        self, online_group: list[Ticket], member_user: RevelUser, via_companion: bool
    ) -> None:
        lead, companions = lead_and_companions(online_group)
        given = companions[0] if via_companion else lead
        assert _tier_sold(lead) == 3

        with patch("stripe.Refund.create") as create:
            create.return_value.id = "re_1"
            result = cancel_ticket_by_user(_full(given), member_user, reason="plans", now=timezone.now())

        assert statuses(online_group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        assert create.call_count == 1
        assert result.ticket.pk == lead.pk
        assert result.refund_amount == Decimal("20.00")  # 50% of the group price, on the lead's payment
        rows = list(Refund.objects.filter(payment__ticket__group_id=lead.pk))
        assert [(r.payment.ticket_id, r.amount) for r in rows] == [(lead.pk, Decimal("20.00"))]
        for member in Ticket.objects.filter(group_id=lead.pk):
            assert member.cancellation_source == CancellationSource.USER
            assert member.cancelled_by == member_user
            assert member.cancellation_reason == "plans"

    def test_refused_once_the_group_is_checked_in(self, online_group: list[Ticket], member_user: RevelUser) -> None:
        """A check-in moves the whole group, so the lead's status speaks for it."""
        lead, companions = lead_and_companions(online_group)
        Ticket.objects.filter(group_id=lead.pk).update(status=Ticket.TicketStatus.CHECKED_IN)

        quote = quote_cancellation(_full(lead), timezone.now())
        preview = build_cancellation_preview(_full(companions[0]), timezone.now())
        assert (quote.can_cancel, quote.reason) == (False, CancellationBlockReason.CHECKED_IN)
        assert preview.can_cancel is False
        with patch("stripe.Refund.create") as create, pytest.raises(CancellationBlocked) as info:
            cancel_ticket_by_user(_full(lead), member_user, reason="", now=timezone.now())

        assert info.value.reason == CancellationBlockReason.CHECKED_IN
        create.assert_not_called()
        assert statuses(online_group) == {Ticket.TicketStatus.CHECKED_IN}
        assert _tier_sold(lead) == 3

    def test_preview_via_a_companion_shows_the_leads_money(self, online_group: list[Ticket]) -> None:
        lead, companions = lead_and_companions(online_group)
        now = timezone.now()

        from_lead = build_cancellation_preview(_full(lead), now)
        from_companion = build_cancellation_preview(_full(companions[0]), now)

        assert from_lead.refund_amount == Decimal("20.00")
        assert from_companion.refund_amount == from_lead.refund_amount
        assert from_companion.windows == from_lead.windows != []

    def test_a_check_in_after_the_quote_blocks_the_cancel_before_any_refund(
        self, online_group: list[Ticket], member_user: RevelUser
    ) -> None:
        """The re-check under the payment locks sees a check-in that landed after the quote."""
        lead, companions = lead_and_companions(online_group)

        def quote_then_check_in(ticket: Ticket, now: t.Any) -> t.Any:
            quote = quote_cancellation(ticket, now)
            Ticket.objects.filter(group_id=lead.pk).update(status=Ticket.TicketStatus.CHECKED_IN)
            return quote

        with (
            patch("stripe.Refund.create") as create,
            patch("events.service.cancellation_service.quote_cancellation", side_effect=quote_then_check_in),
            pytest.raises(CancellationBlocked) as info,
        ):
            cancel_ticket_by_user(_full(lead), member_user, reason="", now=timezone.now())

        assert info.value.reason == CancellationBlockReason.CHECKED_IN
        create.assert_not_called()
        assert _tier_sold(lead) == 3


class TestOrganizer:
    def test_cancel_with_refund_via_a_companion_refunds_the_lead_payment(
        self, online_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(online_group)

        with patch("stripe.Refund.create") as create:
            create.return_value.id = "re_2"
            result = refund_service.admin_cancel_ticket(
                Ticket.objects.select_related("tier").get(pk=companions[0].pk),
                cancelled_by=organization_owner_user,
                reason="venue",
                refund_amount=Decimal("15.00"),
            )

        assert result.pk == lead.pk  # a group is one ticket: the lead answers (#1770)
        assert statuses(online_group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        assert create.call_count == 1
        rows = list(Refund.objects.filter(payment__ticket__group_id=lead.pk))
        assert [(r.payment.ticket_id, r.amount) for r in rows] == [(lead.pk, Decimal("15.00"))]
        assert {m.cancellation_source for m in Ticket.objects.filter(group_id=lead.pk)} == {
            CancellationSource.ORGANIZER
        }

    def test_cancel_takes_a_checked_in_member_too(
        self, online_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(online_group)
        Ticket.objects.filter(pk=companions[0].pk).update(status=Ticket.TicketStatus.CHECKED_IN)

        refund_service.admin_cancel_ticket(
            Ticket.objects.select_related("tier").get(pk=lead.pk),
            cancelled_by=organization_owner_user,
            reason=None,
            refund_amount=None,
        )

        assert statuses(online_group) == {CANCELLED}
        assert _tier_sold(lead) == 0

    def test_refund_without_cancel_via_a_companion_hits_the_lead_payment(
        self, online_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(online_group)

        with patch("stripe.Refund.create") as create:
            create.return_value.id = "re_3"
            row = refund_service.issue_refund_for_ticket(
                Ticket.objects.select_related("tier").get(pk=companions[1].pk),
                amount=Decimal("5.00"),
                initiated_by=organization_owner_user,
                reason="goodwill",
                source=Refund.Source.ORGANIZER_API,
            )

        assert row.payment.ticket_id == lead.pk
        assert create.call_args.kwargs["metadata"]["ticket_id"] == str(lead.pk)
        assert statuses(online_group) == {Ticket.TicketStatus.ACTIVE}

    def test_refund_context_via_a_companion_reports_the_lead_money(self, online_group: list[Ticket]) -> None:
        lead, companions = lead_and_companions(online_group)

        ctx = refund_service.build_refund_context(_full(companions[0]), timezone.now())

        assert ctx.amount_paid == PRICE
        assert ctx.remaining_refundable == PRICE
        assert ctx.policy_suggested_amount == Decimal("20.00")


class TestOffline:
    @pytest.fixture
    def offline_group(self, event: Event, member_user: RevelUser) -> list[Ticket]:
        return buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)

    def _load(self, ticket: Ticket) -> Ticket:
        return Ticket.objects.select_related("tier").get(pk=ticket.pk)

    def test_confirm_and_unconfirm_via_a_companion_move_the_group(self, offline_group: list[Ticket]) -> None:
        lead, companions = lead_and_companions(offline_group)

        result = ticket_service.confirm_ticket_payment(self._load(companions[0]))

        assert result.pk == lead.pk  # a group is one ticket: the lead answers (#1770)
        assert statuses(offline_group) == {Ticket.TicketStatus.ACTIVE}
        assert Ticket.objects.get(pk=lead.pk).price_paid == PRICE
        assert {Ticket.objects.get(pk=c.pk).price_paid for c in companions} == {ZERO}

        ticket_service.unconfirm_ticket_payment(self._load(companions[1]))

        assert statuses(offline_group) == {Ticket.TicketStatus.PENDING}

    def test_unconfirm_is_refused_once_a_member_is_checked_in(self, offline_group: list[Ticket]) -> None:
        lead, companions = lead_and_companions(offline_group)
        ticket_service.confirm_ticket_payment(self._load(lead))
        Ticket.objects.filter(pk=companions[0].pk).update(status=Ticket.TicketStatus.CHECKED_IN)

        with pytest.raises(Exception) as info:
            ticket_service.unconfirm_ticket_payment(self._load(lead))

        assert getattr(info.value, "status_code", None) == 409
        assert Ticket.objects.get(pk=lead.pk).status == Ticket.TicketStatus.ACTIVE
        assert Ticket.objects.get(pk=companions[0].pk).status == Ticket.TicketStatus.CHECKED_IN
        assert Ticket.objects.get(pk=companions[1].pk).status == Ticket.TicketStatus.ACTIVE

    def test_cancel_via_a_companion_cancels_the_group(
        self, offline_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(offline_group)

        ticket_service.cancel_offline_ticket(
            self._load(companions[1]), cancelled_by=organization_owner_user, reason="no show"
        )

        assert statuses(offline_group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        assert {m.cancellation_reason for m in Ticket.objects.filter(group_id=lead.pk)} == {"no show"}

    def test_cancelling_twice_is_refused_and_does_not_decrement_again(
        self, offline_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(offline_group)
        TicketTier.objects.filter(pk=lead.tier_id).update(quantity_sold=5)  # other sales share the tier
        ticket_service.cancel_offline_ticket(self._load(lead), cancelled_by=organization_owner_user)

        with pytest.raises(Exception) as info:
            ticket_service.cancel_offline_ticket(self._load(companions[0]), cancelled_by=organization_owner_user)

        assert type(info.value).__name__ == "TicketAlreadyCancelledError"
        assert _tier_sold(lead) == 2

    def test_mark_refunded_via_a_companion_puts_the_money_on_the_lead(
        self, offline_group: list[Ticket], organization_owner_user: RevelUser
    ) -> None:
        lead, companions = lead_and_companions(offline_group)
        ticket_service.confirm_ticket_payment(self._load(lead))

        ticket_service.mark_offline_ticket_refunded(
            self._load(companions[0]), cancelled_by=organization_owner_user, refund_amount=Decimal("30.00")
        )

        assert statuses(offline_group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        assert Ticket.objects.get(pk=lead.pk).offline_refund_amount == Decimal("30.00")
        assert {Ticket.objects.get(pk=c.pk).offline_refund_amount for c in companions} == {ZERO}

    def test_a_single_ticket_is_unchanged(self, event: Event, member_user: RevelUser) -> None:
        tier = make_tier(event, TicketTier.PaymentMethod.OFFLINE, 1)
        ticket = buy_group(event, tier, member_user)[0]
        assert ticket.group_id is None

        ticket_service.confirm_ticket_payment(self._load(ticket))
        ticket_service.cancel_offline_ticket(self._load(ticket), cancelled_by=member_user)

        assert statuses([ticket]) == {CANCELLED}
        assert _tier_sold(ticket) == 0


class TestAtTheDoorRevenueKept:
    """An at-the-door group is paid once its lead is checked in; cancelling it keeps the lead's sale (#1770)."""

    @pytest.fixture
    def door_group(self, event: Event, member_user: RevelUser) -> list[Ticket]:
        group = buy_group(event, make_tier(event, TicketTier.PaymentMethod.AT_THE_DOOR), member_user)
        lead, _companions = lead_and_companions(group)
        # A check-in moves the whole group: every member carries the lead's status.
        Ticket.objects.filter(group_id=lead.pk).update(status=Ticket.TicketStatus.CHECKED_IN)
        return group

    @staticmethod
    def _in_revenue(lead: Ticket, organization: Organization) -> bool:
        from datetime import date

        from events.service.revenue_aggregation import ReportScope, _offline_tickets

        scope = ReportScope(org=organization, event_id=None, date_from=date(2000, 1, 1), date_to=date(2100, 1, 1))
        return _offline_tickets(scope).filter(pk=lead.pk).exists()

    def test_organizer_cancel_keeps_the_lead_in_revenue(
        self, door_group: list[Ticket], organization: Organization, organization_owner_user: RevelUser
    ) -> None:
        lead, _companions = lead_and_companions(door_group)

        ticket_service.cancel_offline_ticket(
            Ticket.objects.select_related("tier").get(pk=lead.pk), cancelled_by=organization_owner_user
        )

        assert statuses(door_group) == {CANCELLED}
        assert Ticket.objects.get(pk=lead.pk).offline_refund_amount == ZERO
        assert self._in_revenue(lead, organization)

    def test_event_cancel_sweep_keeps_the_lead_in_revenue_in_any_order(
        self, door_group: list[Ticket], organization: Organization
    ) -> None:
        lead, companions = lead_and_companions(door_group)

        for ticket in [companions[0], lead, companions[1]]:  # the sweep runs one task per ticket, in any order
            refund_one_cancelled_event_ticket(str(ticket.pk))

        assert statuses(door_group) == {CANCELLED}
        assert Ticket.objects.get(pk=lead.pk).offline_refund_amount == ZERO
        assert self._in_revenue(lead, organization)

    def test_a_checked_in_door_group_is_paid_once(self, door_group: list[Ticket], organization: Organization) -> None:
        """The lead is CHECKED_IN and carries the price: the group's revenue is one price, not N."""
        from datetime import date

        from events.service.revenue_aggregation import ReportScope, event_financials

        lead, companions = lead_and_companions(door_group)
        assert self._in_revenue(lead, organization)
        assert is_offline_paid(Ticket.objects.select_related("tier").get(pk=lead.pk))
        assert [c.price_paid for c in companions] == [ZERO, ZERO]

        scope = ReportScope(org=organization, event_id=None, date_from=date(2000, 1, 1), date_to=date(2100, 1, 1))
        financials = event_financials(lead.event, scope)

        assert [(cf.currency, cf.gross) for cf in financials.by_currency] == [("EUR", PRICE)]

    def test_a_never_paid_door_group_stays_out_of_revenue(
        self, event: Event, member_user: RevelUser, organization: Organization
    ) -> None:
        lead, _ = lead_and_companions(
            buy_group(event, make_tier(event, TicketTier.PaymentMethod.AT_THE_DOOR), member_user)
        )

        assert not self._in_revenue(lead, organization)


class TestAdminDelete:
    def test_deleting_a_lead_deletes_the_whole_group_and_releases_every_place(
        self, event: Event, member_user: RevelUser
    ) -> None:
        group = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, _companions = lead_and_companions(group)
        assert _tier_sold(lead) == 3

        ticket_service.delete_tickets(Ticket.objects.filter(pk=lead.pk))

        assert not Ticket.objects.filter(pk__in=[tk.pk for tk in group]).exists()
        assert _tier_sold(lead) == 0

    def test_a_missing_lead_is_a_404_not_a_500(self, event: Event, member_user: RevelUser) -> None:
        group = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, companions = lead_and_companions(group)
        Ticket.objects.filter(pk=lead.pk).delete()  # an orphan: the companions still point at the lead

        with pytest.raises(Http404):
            ticket_group.lead_of(Ticket.objects.get(pk=companions[0].pk))


class TestWebhookMatcher:
    def _handler(self) -> StripeEventHandler:
        return StripeEventHandler(_completed_checkout_event("cs_x"))

    @pytest.mark.parametrize("cents", [1000, 4000])
    def test_a_dashboard_refund_matches_the_lead_not_the_zero_companions(
        self, online_group: list[Ticket], cents: int
    ) -> None:
        lead, _ = lead_and_companions(online_group)
        candidates = list(Payment.objects.filter(ticket__group_id=lead.pk).order_by("pk"))
        assert len(candidates) == 3

        matched = self._handler()._match_refund_to_payments({"id": "re_dash", "amount": cents}, candidates)

        assert [p.ticket_id for p in matched] == [lead.pk]


class TestOtherPaths:
    def test_payment_intent_canceled_cancels_the_whole_checkout(self, event: Event, member_user: RevelUser) -> None:
        from events.schema import TicketPurchaseItem
        from events.service.batch_ticket_service import BatchTicketService

        tier = make_tier(event, TicketTier.PaymentMethod.ONLINE)
        result = BatchTicketService(event, tier, member_user).create_batch(
            items=[TicketPurchaseItem(guest_name=f"P{i}") for i in range(3)]
        )
        assert isinstance(result, tuple)
        tickets, reservation_id = result
        Payment.objects.filter(reservation_id=reservation_id).update(stripe_payment_intent_id="pi_gone")
        webhook = MagicMock()
        webhook.data.object = {"id": "pi_gone"}
        webhook.__iter__.return_value = iter({}.items())

        StripeEventHandler(webhook).handle_payment_intent_canceled(webhook)

        assert statuses(tickets) == {CANCELLED}
        assert _tier_sold(tickets[0]) == 0

    def test_event_cancel_sweep_refunds_the_lead_once_and_releases_every_place(
        self, online_group: list[Ticket]
    ) -> None:
        lead, _ = lead_and_companions(online_group)

        with patch("stripe.Refund.create") as create:
            create.return_value.id = "re_sweep"
            for ticket in online_group:
                refund_one_cancelled_event_ticket(str(ticket.pk))

        assert create.call_count == 1
        assert statuses(online_group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        assert list(
            Refund.objects.filter(payment__ticket__group_id=lead.pk).values_list("payment__ticket_id", "amount")
        ) == [(lead.pk, PRICE)]

    def test_event_cancel_sweep_gives_back_one_discount_use_for_a_pending_group(
        self, event: Event, member_user: RevelUser, organization: Organization
    ) -> None:
        """Only the lead carries the code, so a PENDING group gives back one use, not one per person."""
        from events.models import DiscountCode

        code = DiscountCode.objects.create(
            code="SWEEP",
            organization=organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("25.00"),
            currency="EUR",
            is_active=True,
            times_used=2,
        )
        group = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, _ = lead_and_companions(group)
        Ticket.objects.filter(pk=lead.pk).update(discount_code=code)
        assert statuses(group) == {Ticket.TicketStatus.PENDING}

        for ticket in group:
            refund_one_cancelled_event_ticket(str(ticket.pk))

        code.refresh_from_db()
        assert code.times_used == 1
        assert statuses(group) == {CANCELLED}
        assert _tier_sold(lead) == 0

    def test_event_cancel_sweep_keeps_a_paid_offline_group_sale_like_an_organizer_cancel(
        self, event: Event, member_user: RevelUser
    ) -> None:
        group = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
        lead, companions = lead_and_companions(group)
        ticket_service.confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))

        for ticket in [*companions, lead]:  # companions first: the lead is stamped once, by whoever comes first
            refund_one_cancelled_event_ticket(str(ticket.pk))

        assert statuses(group) == {CANCELLED}
        assert _tier_sold(lead) == 0
        # The lead keeps the sale; companions get the same 0.00 stamp as on an organizer cancel (cancel_companions).
        assert set(Ticket.objects.filter(group_id=lead.pk).values_list("offline_refund_amount", flat=True)) == {ZERO}
        assert Ticket.objects.get(pk=lead.pk).price_paid == PRICE
        assert not Refund.objects.filter(payment__ticket__group_id=lead.pk).exists()

    def test_expiry_reclaims_the_whole_unpaid_checkout(self, event: Event, member_user: RevelUser) -> None:
        from events.schema import TicketPurchaseItem
        from events.service.batch_ticket_service import BatchTicketService

        tier = make_tier(event, TicketTier.PaymentMethod.ONLINE)
        result = BatchTicketService(event, tier, member_user).create_batch(
            items=[TicketPurchaseItem(guest_name=f"P{i}") for i in range(3)]
        )
        assert isinstance(result, tuple)
        tickets, reservation_id = result
        Payment.objects.filter(reservation_id=reservation_id).update(expires_at=timezone.now() - timedelta(minutes=1))

        assert cleanup_expired_payments() == 3

        assert not Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).exists()
        assert _tier_sold(tickets[0]) == 0


def test_account_deletion_snapshot_names_the_lead_but_not_the_companions(event: Event, member_user: RevelUser) -> None:
    """A blank companion name stays blank: the companion is not the buyer (#1770). The lead gets the buyer's name."""
    from events.service.account_deletion_service import KeptHoldings, snapshot_holders

    member_user.first_name, member_user.last_name = "Ada", "Lovelace"
    member_user.save(update_fields=["first_name", "last_name"])
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).update(guest_name="")

    snapshot_holders(member_user, KeptHoldings(ticket_ids=frozenset(tk.pk for tk in tickets), pass_ids=frozenset()))

    names = dict(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("pk", "guest_name"))
    assert names[lead.pk] == "Ada Lovelace"
    assert {names[c.pk] for c in companions} == {""}
