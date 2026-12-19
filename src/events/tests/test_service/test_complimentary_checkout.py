"""Complimentary ticket for an invitee whose invitation waives purchase (#1961), at the service level."""

import datetime
import typing as t
from decimal import Decimal
from unittest import mock

import pytest
from ninja.errors import HttpError

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    DiscountCode,
    Event,
    EventInvitation,
    Organization,
    Payment,
    PriceCategory,
    Ticket,
    TicketSaleSource,
    TicketTier,
    VenueSeat,
)
from events.schema import TicketPurchaseItem
from events.service import check_in_service, revenue_aggregation, ticket_service
from events.service.batch_ticket_service import BatchTicketService, CartGroup

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod
ALL_METHODS = [PM.FREE, PM.ONLINE, PM.OFFLINE, PM.AT_THE_DOOR]
SeatedEvent = tuple[Event, list[VenueSeat]]


@pytest.fixture
def buyer(revel_user_factory: RevelUserFactory) -> RevelUser:
    """The invited buyer."""
    return revel_user_factory(username="invitee@example.com", email="invitee@example.com")


@pytest.fixture(autouse=True)
def stripe_org(organization: Organization, event: Event) -> None:
    """Connect Stripe and lift the per-user ticket cap, so the second checkout reaches the normal path."""
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    event.max_tickets_per_user = None
    event.save(update_fields=["max_tickets_per_user"])


def _tier(event: Event, method: str, **extra: t.Any) -> TicketTier:
    price = Decimal("0") if method == PM.FREE else Decimal("50.00")
    fields: dict[str, t.Any] = {"name": f"T-{method}", "price": price, "currency": "EUR"}
    fields.update(extra)
    return TicketTier.objects.create(event=event, payment_method=method, total_quantity=10, **fields)


def _invite(event: Event, user: RevelUser, waives: bool = True) -> EventInvitation:
    return EventInvitation.objects.create(event=event, user=user, waives_purchase=waives)


def _buy(
    event: Event,
    tier: TicketTier,
    user: RevelUser,
    n: int = 1,
    code: DiscountCode | None = None,
    pwyc: Decimal | None = None,
) -> t.Any:
    items = [TicketPurchaseItem(guest_name=f"G{i}") for i in range(n)]
    group = CartGroup(tier=tier, items=items, pwyc_amount=pwyc)
    return BatchTicketService(event, user=user, groups=[group], discount_code=code).create_batch()


def _assert_comp(tickets: t.Any, tier: TicketTier, n: int = 1) -> None:
    assert isinstance(tickets, list)
    assert len(tickets) == n
    for tk in tickets:
        assert tk.status == Ticket.TicketStatus.ACTIVE
        # A FREE tier takes the normal free path (price_paid stays NULL); every other method records 0.00.
        assert tk.price_paid == (None if tier.payment_method == PM.FREE else Decimal("0.00"))
    assert not Payment.objects.filter(ticket__in=tickets).exists()


@pytest.mark.parametrize("method", ALL_METHODS)
def test_waived_invitee_gets_free_active_ticket(event: Event, buyer: RevelUser, method: str) -> None:
    """One ACTIVE ticket on every payment method (0.00 comp; NULL on FREE), no Payment row, no Stripe call."""
    tier = _tier(event, method)
    _invite(event, buyer)
    with mock.patch("stripe.checkout.Session.create") as create:
        result = _buy(event, tier, buyer)
        create.assert_not_called()
    _assert_comp(result, tier)
    tier.refresh_from_db()
    assert tier.quantity_sold == 1


@pytest.mark.parametrize("method", ALL_METHODS)
def test_waived_invitee_gets_comp_on_seated_tier(seated_event: SeatedEvent, buyer: RevelUser, method: str) -> None:
    """A seated USER_CHOICE tier of any payment method comps the chosen seat."""
    event, seats = seated_event
    tier = _tier(event, method, sector=seats[0].sector, seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE)
    _invite(event, buyer)
    items = [TicketPurchaseItem(guest_name="G", seat_id=seats[0].id)]
    result = BatchTicketService(event, user=buyer, groups=[CartGroup(tier=tier, items=items)]).create_batch()
    _assert_comp(result, tier)
    assert Ticket.objects.get(event=event, user=buyer).seat_id == seats[0].id


def test_category_priced_seated_tier_is_zero(seated_event: SeatedEvent, buyer: RevelUser) -> None:
    """A category-priced seat is comped at 0.00, not the seat's category price."""
    event, seats = seated_event
    category = PriceCategory.objects.create(venue=seats[0].sector.venue, name="Gold", color="#aa8800")
    VenueSeat.objects.filter(id=seats[0].id).update(default_price_category=category)
    tier = _tier(
        event,
        PM.AT_THE_DOOR,
        sector=seats[0].sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
        category_prices={str(category.id): "80"},
    )
    _invite(event, buyer)
    items = [TicketPurchaseItem(guest_name="G", seat_id=seats[0].id)]
    result = BatchTicketService(event, user=buyer, groups=[CartGroup(tier=tier, items=items)]).create_batch()
    _assert_comp(result, tier)


def test_group_tier_is_zero_on_every_row(event: Event, buyer: RevelUser) -> None:
    """A group tier (2 people per ticket) comps both rows at 0.00."""
    tier = _tier(event, PM.OFFLINE, people_per_ticket=2)
    _invite(event, buyer)
    result = _buy(event, tier, buyer, n=2)
    _assert_comp(result, tier, n=2)


def test_pwyc_tier_needs_amount_but_is_zero(event: Event, buyer: RevelUser) -> None:
    """PWYC still validates the amount; the comp records 0.00."""
    tier = _tier(event, PM.ONLINE, price_type=TicketTier.PriceType.PWYC, price=Decimal("10"), pwyc_min=Decimal("5"))
    _invite(event, buyer)
    with pytest.raises(HttpError) as exc:
        _buy(event, tier, buyer)
    assert exc.value.status_code == 400
    result = _buy(event, tier, buyer, pwyc=Decimal("20"))
    _assert_comp(result, tier)


def test_discount_code_is_ignored(event: Event, buyer: RevelUser, organization: Organization) -> None:
    """The waiver wins: the code is not consumed and not recorded on the ticket."""
    tier = _tier(event, PM.OFFLINE)
    code = DiscountCode.objects.create(
        code="TEN",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("10.00"),
        max_uses=5,
        is_active=True,
    )
    _invite(event, buyer)
    result = _buy(event, tier, buyer, code=code)
    _assert_comp(result, tier)
    code.refresh_from_db()
    assert code.times_used == 0
    assert result[0].discount_code is None


@pytest.mark.parametrize("n", [2, 3])
def test_multi_ticket_cart_is_rejected(event: Event, buyer: RevelUser, n: int) -> None:
    """A waived invitee asking for more than one ticket gets a 400 and nothing is created."""
    tier = _tier(event, PM.OFFLINE)
    _invite(event, buyer)
    with pytest.raises(HttpError) as exc:
        _buy(event, tier, buyer, n=n)
    assert exc.value.status_code == 400
    assert "complimentary invitation covers one ticket" in str(exc.value.message)
    assert not Ticket.objects.filter(event=event).exists()


def test_two_group_cart_is_rejected(event: Event, buyer: RevelUser) -> None:
    """Two tiers in one cart is not one ticket."""
    t1, t2 = _tier(event, PM.OFFLINE, name="A"), _tier(event, PM.OFFLINE, name="B")
    _invite(event, buyer)
    groups = [
        CartGroup(tier=t1, items=[TicketPurchaseItem(guest_name="a")]),
        CartGroup(tier=t2, items=[TicketPurchaseItem(guest_name="b")]),
    ]
    with pytest.raises(HttpError) as exc:
        BatchTicketService(event, user=buyer, groups=groups).create_batch()
    assert exc.value.status_code == 400
    assert not Ticket.objects.filter(event=event).exists()


def test_waived_invitee_free_tier_multi_ticket_cart_is_allowed(event: Event, buyer: RevelUser) -> None:
    """A waiver is moot on a FREE tier (#1961): two tickets are fine, both ACTIVE with price_paid NULL."""
    tier = _tier(event, PM.FREE)
    _invite(event, buyer)
    result = _buy(event, tier, buyer, n=2)
    _assert_comp(result, tier, n=2)
    tier.refresh_from_db()
    assert tier.quantity_sold == 2


def test_second_checkout_takes_normal_path(event: Event, buyer: RevelUser) -> None:
    """Once a comp is held, an ONLINE checkout reserves a PENDING paid ticket."""
    tier = _tier(event, PM.ONLINE)
    _invite(event, buyer)
    _assert_comp(_buy(event, tier, buyer), tier)
    result = _buy(event, tier, buyer)
    assert isinstance(result, tuple)
    tickets, reservation_id = result
    assert reservation_id
    assert tickets[0].status == Ticket.TicketStatus.PENDING
    assert Payment.objects.filter(reservation_id=reservation_id).exists()


def test_cancelled_comp_makes_waiver_usable_again(event: Event, buyer: RevelUser) -> None:
    """A CANCELLED comp does not count as held."""
    tier = _tier(event, PM.ONLINE)
    _invite(event, buyer)
    first = _buy(event, tier, buyer)
    Ticket.objects.filter(pk=first[0].pk).update(status=Ticket.TicketStatus.CANCELLED)
    _assert_comp(_buy(event, tier, buyer), tier)


def test_sold_out_tier_still_429(event: Event, buyer: RevelUser) -> None:
    """Capacity is enforced even for a comp."""
    tier = _tier(event, PM.OFFLINE)
    TicketTier.objects.filter(pk=tier.pk).update(quantity_sold=10)
    tier.refresh_from_db()
    _invite(event, buyer)
    with pytest.raises(HttpError) as exc:
        _buy(event, tier, buyer)
    assert exc.value.status_code == 429


@pytest.mark.parametrize("case", ["no_waiver", "other_user", "other_event"])
def test_no_waiver_takes_normal_path(
    event: Event, buyer: RevelUser, revel_user_factory: RevelUserFactory, organization: Organization, case: str
) -> None:
    """Without a matching waiving invitation an ONLINE checkout reserves and is not a comp."""
    tier = _tier(event, PM.ONLINE)
    if case == "no_waiver":
        _invite(event, buyer, waives=False)
    elif case == "other_user":
        _invite(event, revel_user_factory(username="other@example.com", email="other@example.com"))
    else:
        other_event = Event.objects.create(
            organization=organization,
            name="Other",
            slug="other",
            event_type=Event.EventType.PUBLIC,
            visibility=Event.Visibility.PUBLIC,
            status="open",
            max_attendees=10,
            start=event.start + datetime.timedelta(days=1),
            requires_ticket=True,
        )
        _invite(other_event, buyer)
    result = _buy(event, tier, buyer)
    assert isinstance(result, tuple)
    assert result[0][0].status == Ticket.TicketStatus.PENDING
    assert result[0][0].price_paid is None


def test_guest_is_never_waived_online(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """A guest user with a waiving invitation on an ONLINE tier still reserves and pays."""
    guest = revel_user_factory(username="guest@example.com", email="guest@example.com", guest=True)
    tier = _tier(event, PM.ONLINE)
    _invite(event, guest)
    result = _buy(event, tier, guest)
    assert isinstance(result, tuple)
    assert result[0][0].status == Ticket.TicketStatus.PENDING
    assert Payment.objects.filter(reservation_id=result[1]).exists()


def test_confirmed_guest_is_never_waived_offline(event: Event, revel_user_factory: RevelUserFactory) -> None:
    """A guest (email already confirmed) on an OFFLINE tier gets the normal ticket: price_paid stays NULL."""
    guest = revel_user_factory(username="guest2@example.com", email="guest2@example.com", guest=True)
    tier = _tier(event, PM.OFFLINE)
    _invite(event, guest)
    result = _buy(event, tier, guest)
    assert result[0].price_paid is None


def test_offline_comp_adds_zero_gross_to_revenue(event: Event, buyer: RevelUser, organization: Organization) -> None:
    """An offline comp is in the report at 0.00 gross."""
    tier = _tier(event, PM.OFFLINE)
    _invite(event, buyer)
    result = _buy(event, tier, buyer)
    Ticket.objects.filter(pk=result[0].pk).update(created_at=event.start)
    today = datetime.date.today()
    scope = revenue_aggregation.ReportScope(
        org=organization,
        event_id=event.pk,
        date_from=today - datetime.timedelta(days=30),
        date_to=today + datetime.timedelta(days=30),
    )
    data = revenue_aggregation.build_revenue_report_data(scope)
    assert len(data.sections) == 1
    section = data.sections[0]
    assert section.sold_count == 1
    assert [row.gross for row in section.transactions] == [Decimal("0.00")]


# --- sale_source marker, lifecycle guards and the fresh waiver read (#1961) ---


def _percent_code(organization: Organization, value: str) -> DiscountCode:
    return DiscountCode.objects.create(
        code="PCT",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal(value),
        max_uses=5,
        is_active=True,
    )


@pytest.mark.parametrize("method", [PM.ONLINE, PM.OFFLINE])
def test_waived_checkout_stamps_invitation_comp(event: Event, buyer: RevelUser, method: str) -> None:
    """A waived checkout records INVITATION_COMP, on the online and on the offline path."""
    tier = _tier(event, method)
    _invite(event, buyer)
    result = _buy(event, tier, buyer)
    _assert_comp(result, tier)
    assert result[0].sale_source == TicketSaleSource.INVITATION_COMP


def test_free_tier_ticket_keeps_checkout_source(event: Event, buyer: RevelUser) -> None:
    """A waiver is moot on a FREE tier: the ticket keeps CHECKOUT, it is not a comp."""
    tier = _tier(event, PM.FREE)
    result = _buy(event, tier, buyer)
    assert result[0].sale_source == TicketSaleSource.CHECKOUT


def test_zeroed_online_cart_keeps_checkout_source(event: Event, buyer: RevelUser, organization: Organization) -> None:
    """A 100% discount code zeroes an ONLINE cart without a waiver: free checkout, still CHECKOUT."""
    tier = _tier(event, PM.ONLINE)
    result = _buy(event, tier, buyer, code=_percent_code(organization, "100.00"))
    assert isinstance(result, list)
    assert result[0].status == Ticket.TicketStatus.ACTIVE
    assert result[0].sale_source == TicketSaleSource.CHECKOUT


@pytest.mark.parametrize("change", ["revoke", "delete"])
def test_waiver_revoked_after_the_pre_lock_read_is_not_a_comp(event: Event, buyer: RevelUser, change: str) -> None:
    """The waiver is read again at decision time: an organizer who revokes it after the early read wins."""
    tier = _tier(event, PM.ONLINE)
    _invite(event, buyer)
    group = CartGroup(tier=tier, items=[TicketPurchaseItem(guest_name="G")])
    service = BatchTicketService(event, user=buyer, groups=[group])
    from accounts.service.account_erasure import lock_account_for_checkout as real_lock

    def lock_then_revoke(user: RevelUser) -> None:
        real_lock(user)
        assert service._buyer_invitation is not None  # the cached, pre-lock read still says "waived"
        qs = EventInvitation.objects.filter(event=event, user=buyer)
        if change == "revoke":
            qs.update(waives_purchase=False)
        else:
            qs.delete()

    with mock.patch(
        "events.service.batch_ticket_service.service.lock_account_for_checkout", side_effect=lock_then_revoke
    ):
        result = service.create_batch()
    assert isinstance(result, tuple)
    tickets, reservation_id = result
    assert reservation_id
    assert tickets[0].status == Ticket.TicketStatus.PENDING
    assert tickets[0].sale_source == TicketSaleSource.CHECKOUT


def _comp_ticket(event: Event, user: RevelUser, tier: TicketTier, source: str) -> Ticket:
    return Ticket.objects.create(
        event=event,
        user=user,
        tier=tier,
        guest_name="G",
        status=Ticket.TicketStatus.ACTIVE,
        price_paid=Decimal("0.00"),
        sale_source=source,
    )


@pytest.mark.parametrize("source", [TicketSaleSource.INVITATION_COMP, TicketSaleSource.BOX_OFFICE_COMP])
def test_unconfirm_refuses_a_comp(event: Event, buyer: RevelUser, source: str) -> None:
    """A comp has no payment to undo: 409, and the ticket stays ACTIVE at 0.00."""
    tier = _tier(event, PM.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5"))
    ticket = _comp_ticket(event, buyer, tier, source)
    with pytest.raises(HttpError) as exc:
        ticket_service.unconfirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=ticket.pk))
    assert exc.value.status_code == 409
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.ACTIVE
    assert ticket.price_paid == Decimal("0.00")


def test_unconfirm_still_works_on_a_paid_pwyc_ticket(event: Event, buyer: RevelUser) -> None:
    """A normal confirmed PWYC offline ticket unconfirms: PENDING and the typed price cleared."""
    tier = _tier(event, PM.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5"))
    ticket = _comp_ticket(event, buyer, tier, TicketSaleSource.CHECKOUT)
    Ticket.objects.filter(pk=ticket.pk).update(price_paid=Decimal("12.00"))
    result = ticket_service.unconfirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=ticket.pk))
    assert result.status == Ticket.TicketStatus.PENDING
    ticket.refresh_from_db()
    assert ticket.price_paid is None


def _legacy_pending_comp(event: Event, user: RevelUser) -> Ticket:
    """A box-office comp that an older release unconfirmed: PENDING, price cleared on a PWYC tier."""
    tier = _tier(event, PM.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5"))
    ticket = _comp_ticket(event, user, tier, TicketSaleSource.BOX_OFFICE_COMP)
    Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.TicketStatus.PENDING, price_paid=None)
    return Ticket.objects.select_related("tier").get(pk=ticket.pk)


def test_confirm_restores_a_legacy_pending_comp_at_zero(event: Event, buyer: RevelUser) -> None:
    """Confirming a comp needs no price and restores its 0.00 (#1961)."""
    ticket = _legacy_pending_comp(event, buyer)
    result = ticket_service.confirm_ticket_payment(ticket)
    assert result.status == Ticket.TicketStatus.ACTIVE
    ticket.refresh_from_db()
    assert ticket.price_paid == Decimal("0.00")


def test_confirm_ignores_a_typed_price_on_a_comp(event: Event, buyer: RevelUser) -> None:
    """No staff flow types a price over a comp: a typed price is ignored and the comp confirms at 0.00."""
    ticket = _legacy_pending_comp(event, buyer)
    result = ticket_service.confirm_ticket_payment(ticket, price_paid=Decimal("20.00"))
    assert result.status == Ticket.TicketStatus.ACTIVE
    ticket.refresh_from_db()
    assert ticket.price_paid == Decimal("0.00")


def _door_pwyc_ticket(event: Event, user: RevelUser, source: str, price: Decimal | None) -> Ticket:
    tier = _tier(event, PM.AT_THE_DOOR, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5"))
    return Ticket.objects.create(
        event=event,
        user=user,
        tier=tier,
        guest_name="G",
        status=Ticket.TicketStatus.ACTIVE,
        price_paid=price,
        sale_source=source,
    )


def test_check_in_ignores_a_typed_price_on_a_comp(
    event: Event, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    """A comp's 0.00 is resolved: a price typed at the door is ignored, the comp checks in at 0.00."""
    ticket = _door_pwyc_ticket(event, buyer, TicketSaleSource.INVITATION_COMP, Decimal("0.00"))
    check_in_service.check_in_ticket(event, ticket.id, organization_owner_user, Decimal("20.00"), force=True)
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    assert ticket.price_paid == Decimal("0.00")


def test_check_in_restores_a_legacy_pending_comp_at_zero(
    event: Event, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    """A single comp an older release unconfirmed (PENDING, no price, OFFLINE PWYC) checks in at 0.00."""
    ticket = _legacy_pending_comp(event, buyer)
    check_in_service.check_in_ticket(event, ticket.id, organization_owner_user, Decimal("20.00"), force=True)
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    assert ticket.price_paid == Decimal("0.00")


def test_check_in_of_a_comp_without_a_price_works(
    event: Event, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    """A comp checks in without a price and keeps 0.00."""
    ticket = _door_pwyc_ticket(event, buyer, TicketSaleSource.INVITATION_COMP, Decimal("0.00"))
    check_in_service.check_in_ticket(event, ticket.id, organization_owner_user, force=True)
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    assert ticket.price_paid == Decimal("0.00")


def test_check_in_records_a_typed_price_on_a_normal_pwyc_ticket(
    event: Event, buyer: RevelUser, organization_owner_user: RevelUser
) -> None:
    """The comp exclusion leaves the ordinary PWYC door flow alone."""
    ticket = _door_pwyc_ticket(event, buyer, TicketSaleSource.CHECKOUT, None)
    check_in_service.check_in_ticket(event, ticket.id, organization_owner_user, Decimal("20.00"), force=True)
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.CHECKED_IN
    assert ticket.price_paid == Decimal("20.00")
