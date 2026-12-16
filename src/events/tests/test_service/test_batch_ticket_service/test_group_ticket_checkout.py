"""Group tickets at checkout (#1770): one ticket row per person, one price per group of N."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import DiscountCode, Event, Organization, Payment, Ticket, TicketTier
from events.schema import TicketPurchaseItem
from events.service import guest as guest_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.batch_ticket_service.context import assert_group_names
from events.service.discount_code_service import validate_cart_discount
from events.service.seating import box_office
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.test_series_pass.test_backfill import _completed_checkout_event

pytestmark = pytest.mark.django_db

PRICE = Decimal("40.00")


@pytest.fixture
def event(organization: Organization) -> Event:
    """Public event with no event-wide cap and no required names (each test opts in)."""
    organization.stripe_account_id = "acct_group"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.vat_country_code = "AT"
    organization.vat_rate = Decimal("20.00")
    organization.save()
    return Event.objects.create(
        organization=organization,
        name="Group Event",
        slug="group-event",
        event_type=Event.EventType.PUBLIC,
        start=timezone.now() + timedelta(days=7),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
        max_tickets_per_user=None,
        require_ticket_names=False,
        can_attend_without_login=True,
    )


@pytest.fixture
def named_buyer(member_user: RevelUser) -> RevelUser:
    """A buyer with a real name, so a companion wrongly defaulted to it would show."""
    member_user.first_name, member_user.last_name = "Bea", "Buyer"
    member_user.save()
    return member_user


def _tier(event: Event, method: TicketTier.PaymentMethod, size: int = 2, **kw: t.Any) -> TicketTier:
    defaults: dict[str, t.Any] = {
        "name": f"Group {method} {size}",
        "price": PRICE if method != TicketTier.PaymentMethod.FREE else Decimal("0.00"),
        "currency": "EUR",
        "payment_method": method,
        "people_per_ticket": size,
        "total_quantity": 100 - (100 % size),
    }
    defaults.update(kw)
    return TicketTier.objects.create(event=event, **defaults)


def _items(count: int, named: bool = True) -> list[TicketPurchaseItem]:
    return [TicketPurchaseItem(guest_name=f"P{i}" if named else None) for i in range(count)]


def _buy(event: Event, tier: TicketTier, user: RevelUser, count: int, **kw: t.Any) -> list[Ticket]:
    result = BatchTicketService(event, tier, user, discount_code=kw.pop("discount_code", None)).create_batch(
        items=kw.pop("items", None) or _items(count), pwyc_amount=kw.pop("pwyc_amount", None)
    )
    assert isinstance(result, list)
    return result


def _assert_group_rows(tickets: list[Ticket], size: int) -> None:
    assert len(tickets) % size == 0
    for start in range(0, len(tickets), size):
        chunk = tickets[start : start + size]
        assert {tk.group_id for tk in chunk} == {chunk[0].id}


class TestCreatedRows:
    @pytest.mark.parametrize("method", [TicketTier.PaymentMethod.FREE, TicketTier.PaymentMethod.OFFLINE])
    @pytest.mark.parametrize("size", [2, 3])
    def test_rows_group_id_prices_and_quantity(
        self, event: Event, member_user: RevelUser, method: TicketTier.PaymentMethod, size: int
    ) -> None:
        tier = _tier(event, method, size)

        tickets = _buy(event, tier, member_user, size * 2)

        assert len(tickets) == size * 2
        _assert_group_rows(tickets, size)
        assert tickets[0].group_id != tickets[size].group_id
        paid = PRICE if method == TicketTier.PaymentMethod.OFFLINE else Decimal("0.00")
        for index, ticket in enumerate(tickets):
            assert ticket.price_paid == (paid if index % size == 0 else Decimal("0.00"))
        tier.refresh_from_db()
        assert tier.quantity_sold == size * 2

    def test_at_the_door(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.AT_THE_DOOR, 2)

        tickets = _buy(event, tier, member_user, 2)

        _assert_group_rows(tickets, 2)
        assert [tk.price_paid for tk in tickets] == [PRICE, Decimal("0.00")]
        assert all(tk.status == Ticket.TicketStatus.ACTIVE for tk in tickets)

    def test_single_ticket_tier_is_unchanged(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 1)

        tickets = _buy(event, tier, member_user, 2)

        assert all(tk.group_id is None for tk in tickets)
        assert [tk.price_paid for tk in tickets] == [None, None]

    def test_pwyc_lead_carries_amount(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(
            event,
            TicketTier.PaymentMethod.OFFLINE,
            2,
            price_type=TicketTier.PriceType.PWYC,
            pwyc_min=Decimal("5.00"),
        )

        tickets = _buy(event, tier, member_user, 2, pwyc_amount=Decimal("12.50"))

        assert [tk.price_paid for tk in tickets] == [Decimal("12.50"), Decimal("0.00")]


class TestDiscount:
    def _code(self, organization: Organization, **kw: t.Any) -> DiscountCode:
        return DiscountCode.objects.create(
            code="G10",
            organization=organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("25.00"),
            currency="EUR",
            is_active=True,
            max_uses_per_user=5,
            **kw,
        )

    def test_code_sits_on_the_lead_only_and_counts_groups(
        self, event: Event, member_user: RevelUser, organization: Organization
    ) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        code = self._code(organization)

        tickets = _buy(event, tier, member_user, 4, discount_code=code)

        assert [tk.discount_code_id is not None for tk in tickets] == [True, False, True, False]
        assert tickets[0].discount_amount == Decimal("10.00")
        assert tickets[1].discount_amount is None
        assert [tk.price_paid for tk in tickets] == [Decimal("30.00"), Decimal("0.00")] * 2
        code.refresh_from_db()
        assert code.times_used == 2  # two groups, not four people

    def test_usage_limit_counts_groups(self, event: Event, member_user: RevelUser, organization: Organization) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 3)
        code = self._code(organization, max_uses=1)

        _buy(event, tier, member_user, 3, discount_code=code)  # one group of 3 uses the single use

        code.refresh_from_db()
        assert code.times_used == 1
        with pytest.raises(HttpError) as exc:  # the second group finds the single use gone
            _buy(event, tier, member_user, 3, discount_code=code)
        assert exc.value.status_code == 400
        code.refresh_from_db()
        assert code.times_used == 1
        assert Ticket.objects.filter(tier=tier).count() == 3

    def test_cart_pre_check_counts_groups_not_people(
        self, event: Event, member_user: RevelUser, organization: Organization
    ) -> None:
        """A group of 3 under the default one use per buyer passes the pre-check, as checkout counts one use."""
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 3)
        code = DiscountCode.objects.create(
            code="ONE",
            organization=organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("25.00"),
            currency="EUR",
            is_active=True,
        )
        assert code.max_uses_per_user == 1
        groups = [CartGroup(tier=tier, items=_items(3))]

        validated, tier_ids = validate_cart_discount("ONE", event, groups, member_user)

        assert tier_ids == {tier.pk}
        _buy(event, tier, member_user, 3, discount_code=validated)
        code.refresh_from_db()
        assert code.times_used == 1
        with pytest.raises(HttpError) as exc:
            validate_cart_discount("ONE", event, groups, member_user)
        assert exc.value.status_code == 400


class TestShapeAndLimits:
    def test_item_count_must_be_a_multiple_of_the_group_size(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 3)

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 4)

        assert exc.value.status_code == 400
        assert "groups of 3" in exc.value.message
        assert not Ticket.objects.filter(event=event).exists()

    def test_tier_cap_counts_groups(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, max_tickets_per_user=1)

        _buy(event, tier, member_user, 2)  # one group fits a cap of one

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 2)
        assert exc.value.status_code == 400
        assert "maximum number of tickets for this tier" in exc.value.message
        assert Ticket.objects.filter(tier=tier).count() == 2

    def test_tier_cap_refuses_two_groups_at_once(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, max_tickets_per_user=1)

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 4)

        assert exc.value.status_code == 400
        assert "more ticket(s) for this tier" in exc.value.message
        assert not Ticket.objects.filter(tier=tier).exists()

    def test_tier_cap_message_reports_places(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 3, max_tickets_per_user=2)
        _buy(event, tier, member_user, 3)  # one of two groups held

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 6)  # two groups asked, one left

        assert exc.value.status_code == 400
        assert "only purchase 3 more ticket(s)" in exc.value.message  # one group = three places

    def test_groups_available_never_goes_negative(self, event: Event) -> None:
        from types import SimpleNamespace

        from events.schema import TicketTierDetailSchema, TicketTierSchema

        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 4, total_quantity=8)
        TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=8, total_quantity=4)  # lowered under the sales
        tier.refresh_from_db()

        assert TicketTierDetailSchema.resolve_groups_available(tier) == 0
        stub = SimpleNamespace(event=None, total_available=-4, people_per_ticket=4)
        assert TicketTierSchema.resolve_groups_available(stub, None) == 0

    def test_remaining_tickets_is_reported_in_places(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, max_tickets_per_user=2)
        _buy(event, tier, member_user, 2)

        service = BatchTicketService(event, tier, member_user)

        assert service.get_remaining_tickets(tier) == 2  # one group left = two places

    def test_event_cap_counts_places(self, event: Event, member_user: RevelUser) -> None:
        Event.objects.filter(pk=event.pk).update(max_tickets_per_user=3)
        event.refresh_from_db()
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        _buy(event, tier, member_user, 2)

        with pytest.raises(HttpError) as exc:  # one place left, a group needs two
            _buy(event, tier, member_user, 2)
        assert exc.value.status_code == 400
        assert "1 more ticket" in exc.value.message

    def test_a_group_size_changed_before_the_lock_is_refused(self, event: Event, member_user: RevelUser) -> None:
        """The size is re-checked on the LOCKED tier: the pre-lock instance still says 2, the row now says 3."""
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        service = BatchTicketService(event, tier, member_user)
        TicketTier.objects.filter(pk=tier.pk).update(people_per_ticket=3)

        with pytest.raises(HttpError) as exc:
            service.create_batch(items=_items(2))

        assert exc.value.status_code == 400
        assert "groups of 3" in exc.value.message
        assert not Ticket.objects.filter(tier=tier).exists()
        assert TicketTier.objects.get(pk=tier.pk).quantity_sold == 0

    def test_event_cap_zero_does_not_block_saving_an_event_with_single_tiers(
        self, event: Event, member_user: RevelUser
    ) -> None:
        """A cap of 0 is below every size; a size-1 tier must not count as a conflict (a counter write saves)."""
        _tier(event, TicketTier.PaymentMethod.OFFLINE, 1)
        Event.objects.filter(pk=event.pk).update(max_tickets_per_user=0)
        event.refresh_from_db()

        event.attendee_count = 5
        event.save(update_fields=["attendee_count"])  # raised ValidationError before the fix

        assert Event.objects.get(pk=event.pk).attendee_count == 5

    def test_tier_capacity_counts_places(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, total_quantity=4)

        _buy(event, tier, member_user, 2)
        _buy(event, tier, member_user, 2)

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 2)
        assert exc.value.status_code in (400, 429)
        tier.refresh_from_db()
        assert tier.quantity_sold == 4


class TestNames:
    def test_lead_needs_a_name_when_the_event_requires_names(self, event: Event, member_user: RevelUser) -> None:
        Event.objects.filter(pk=event.pk).update(require_ticket_names=True)
        event.refresh_from_db()
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        items = [TicketPurchaseItem(guest_name=None), TicketPurchaseItem(guest_name="Companion")]

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 2, items=items)

        assert exc.value.status_code == 400
        assert "requires a name on every ticket" in exc.value.message

    def test_companion_name_is_optional_and_stays_blank(self, event: Event, named_buyer: RevelUser) -> None:
        Event.objects.filter(pk=event.pk).update(require_ticket_names=True)
        event.refresh_from_db()
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        items = [TicketPurchaseItem(guest_name="Lead"), TicketPurchaseItem(guest_name=None)]

        tickets = _buy(event, tier, named_buyer, 2, items=items)

        assert [tk.guest_name for tk in tickets] == ["Lead", ""]

    def test_lead_without_a_name_defaults_to_the_buyer_but_the_companion_does_not(
        self, event: Event, named_buyer: RevelUser
    ) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)

        tickets = _buy(event, tier, named_buyer, 2, items=_items(2, named=False))

        assert tickets[0].guest_name == "Bea Buyer"
        assert tickets[1].guest_name == ""

    def test_tier_flag_requires_a_companion_name(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, require_guest_names=True)
        items = [TicketPurchaseItem(guest_name="Lead"), TicketPurchaseItem(guest_name=None)]

        with pytest.raises(HttpError) as exc:
            _buy(event, tier, member_user, 2, items=items)

        assert exc.value.status_code == 400
        assert "name for every person" in exc.value.message
        assert _buy(event, tier, member_user, 2, items=_items(2))  # named companions pass

    def test_names_are_split_per_chunk(self, event: Event) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2)
        Event.objects.filter(pk=event.pk).update(require_ticket_names=True)
        event.refresh_from_db()
        # chunk 2's lead (index 2) is nameless: refused. Index 1 (a companion) being nameless is not.
        items = [
            TicketPurchaseItem(guest_name="A"),
            TicketPurchaseItem(guest_name=None),
            TicketPurchaseItem(guest_name=None),
            TicketPurchaseItem(guest_name="D"),
        ]
        with pytest.raises(HttpError):
            assert_group_names(event, [CartGroup(tier=tier, items=items)])

    def test_guest_precheck_applies_the_same_split(self, event: Event) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.OFFLINE, 2, require_guest_names=True)
        items = [TicketPurchaseItem(guest_name="Lead"), TicketPurchaseItem(guest_name=None)]

        with pytest.raises(HttpError) as exc:
            guest_service.handle_guest_ticket_checkout(
                event, [CartGroup(tier=tier, items=items)], "g@example.com", "G", "Uest"
            )

        assert "name for every person" in exc.value.message


class TestBoxOffice:
    def test_reads_the_group_size_under_the_tier_lock(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.AT_THE_DOOR, 1)
        stale = TicketTier.objects.get(pk=tier.pk)  # the controller's copy: size 1
        TicketTier.objects.filter(pk=tier.pk).update(people_per_ticket=2)  # committed before sell locks the row

        with pytest.raises(HttpError) as exc:
            box_office.sell(
                event,
                stale,
                seat_id=uuid4(),
                payment_method=TicketTier.PaymentMethod.AT_THE_DOOR,
                recipient=member_user,
            )

        assert exc.value.status_code == 400
        assert "box office" in exc.value.message
        assert not Ticket.objects.filter(tier=tier).exists()
        assert TicketTier.objects.get(pk=tier.pk).quantity_sold == 0

    def test_refuses_a_group_tier(self, event: Event, member_user: RevelUser) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.AT_THE_DOOR, 2)

        with pytest.raises(HttpError) as exc:
            box_office.sell(
                event,
                tier,
                seat_id=uuid4(),
                payment_method=TicketTier.PaymentMethod.AT_THE_DOOR,
                recipient=member_user,
            )

        assert exc.value.status_code == 400
        assert "box office" in exc.value.message
        assert not Ticket.objects.filter(tier=tier).exists()


class TestOnline:
    def _reserve(self, event: Event, user: RevelUser, size: int = 2, **kw: t.Any) -> tuple[list[Ticket], t.Any]:
        tier = _tier(event, TicketTier.PaymentMethod.ONLINE, size, **kw)
        result = BatchTicketService(event, tier, user).create_batch(items=_items(size))
        assert isinstance(result, tuple)
        return result

    def test_one_payment_per_person_lead_carries_the_price(self, event: Event, member_user: RevelUser) -> None:
        tickets, reservation_id = self._reserve(event, member_user)

        payments = {p.ticket_id: p for p in Payment.objects.filter(reservation_id=reservation_id)}

        assert len(payments) == 2
        _assert_group_rows(tickets, 2)
        assert payments[tickets[0].id].amount == PRICE
        assert payments[tickets[1].id].amount == Decimal("0.00")
        assert payments[tickets[1].id].platform_fee == Decimal("0.00")
        assert tickets[0].price_paid is None  # online never stamps (#758)

    def test_stripe_lines_are_per_payment_and_reconcile(self, event: Event, member_user: RevelUser) -> None:
        from events.service import stripe_service

        _, reservation_id = self._reserve(event, member_user, 3)
        payments = list(Payment.objects.filter(reservation_id=reservation_id).order_by("amount"))

        items = stripe_service._build_line_items(payments, payments[0].ticket.tier)
        stripe_service._reconcile_line_items(items, payments, "EUR")

        assert sorted(i["price_data"]["unit_amount"] for i in items) == [0, 0, 4000]

    def test_webhook_activates_every_member_of_the_group(
        self, event: Event, member_user: RevelUser, django_capture_on_commit_callbacks: t.Any
    ) -> None:
        tickets, reservation_id = self._reserve(event, member_user)
        Payment.objects.filter(reservation_id=reservation_id).update(stripe_session_id="cs_group_1")

        webhook = _completed_checkout_event("cs_group_1")
        with django_capture_on_commit_callbacks(execute=False):
            StripeEventHandler(webhook).handle_checkout_session_completed(webhook)

        assert set(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("status", flat=True)) == {
            Ticket.TicketStatus.ACTIVE
        }
        assert set(Payment.objects.filter(reservation_id=reservation_id).values_list("status", flat=True)) == {
            Payment.PaymentStatus.SUCCEEDED
        }

    def test_group_with_a_price_does_not_reroute_to_free(
        self, event: Event, member_user: RevelUser, organization: Organization
    ) -> None:
        tier = _tier(event, TicketTier.PaymentMethod.ONLINE, 2)
        code = DiscountCode.objects.create(
            code="HALF",
            organization=organization,
            discount_type=DiscountCode.DiscountType.PERCENTAGE,
            discount_value=Decimal("50.00"),
            currency="EUR",
            is_active=True,
        )

        result = BatchTicketService(event, tier, member_user, discount_code=code).create_batch(items=_items(2))

        assert isinstance(result, tuple)  # paid path: a reservation, not a free checkout
        amounts = sorted(Payment.objects.filter(reservation_id=result[1]).values_list("amount", flat=True))
        assert amounts == [Decimal("0.00"), Decimal("20.00")]
