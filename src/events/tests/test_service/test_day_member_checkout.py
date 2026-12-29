"""A checkout with tickets for other people (#2072): the rules, the rows, and what a refusal leaves behind."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core import mail
from django.test import TestCase
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.models import SiteSettings
from events.day_member_errors import (
    DayMemberDeclinedError,
    DayMemberDuplicateError,
    DayMemberError,
    DayMemberIsBuyerError,
    DayMemberLimitError,
    DayMemberNotAllowedError,
    DayMemberRequiredError,
)
from events.exceptions import GuestEmailConfirmationRequired
from events.models import (
    DayMemberNoticeConfirmation,
    DiscountCode,
    Event,
    EventInvitation,
    MembershipRecord,
    MembershipTier,
    Organization,
    Payment,
    SeatHold,
    Ticket,
    TicketDayMember,
    TicketTier,
    Venue,
    VenueSeat,
    VenueSector,
    WaitlistOffer,
)
from events.schema import TicketPurchaseItem
from events.schema.day_member import DayMemberInput
from events.service import day_member_copy, day_member_notice, day_member_service, stripe_service
from events.service.account_deletion_service import KeptHoldings, snapshot_holders
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.service.seating import box_office
from events.tasks.payments import cleanup_expired_payments
from events.tests.payment_step_helpers import fake_stripe, make_event, make_person, make_stripe_ready, pay, session_step

pytestmark = pytest.mark.django_db

PM = TicketTier.PaymentMethod
ANN = "ann@example.org"
BEN = "ben@example.org"


@pytest.fixture(autouse=True)
def site() -> None:
    site = SiteSettings.get_solo()
    site.live_emails = True
    site.save()


@pytest.fixture
def party(organization: Organization) -> Event:
    make_stripe_ready(organization)
    organization.contact_email, organization.contact_email_verified = "board@club.example.org", True
    organization.save()
    return make_event(organization, max_tickets_per_user=None)


@pytest.fixture
def buyer() -> RevelUser:
    return make_person("bruno")


@pytest.fixture
def day_type(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)


class MakeTier(t.Protocol):
    def __call__(self, method: str = PM.FREE, **fields: t.Any) -> TicketTier: ...


@pytest.fixture
def make_tier(party: Event, day_type: MembershipTier) -> MakeTier:
    """A granting tier for up to five tickets, with the organizer notice confirmed."""

    def _make(method: str = PM.FREE, **fields: t.Any) -> TicketTier:
        values: dict[str, t.Any] = {
            "event": party,
            "name": f"Tier {uuid4()}",
            "price": Decimal("0.00") if method == PM.FREE else Decimal("10.00"),
            "currency": "EUR",
            "payment_method": method,
            "total_quantity": 20,
            "grants_membership_tier": day_type,
            "max_tickets_per_user": 5,
        }
        values.update(fields)
        tier = TicketTier.objects.create(**values)
        if tier.grants_membership_tier_id:
            day_member_notice.confirm_for_tier(tier, party.organization.owner, day_member_copy.NOTICE_VERSION)
        return tier

    return _make


def own(**fields: t.Any) -> TicketPurchaseItem:
    return TicketPurchaseItem(**fields)


def other(email: str, name: str = "Ann Other", **fields: t.Any) -> TicketPurchaseItem:
    return TicketPurchaseItem(day_member=DayMemberInput(full_name=name, email=email), **fields)


def buy(
    buyer: RevelUser, tier: TicketTier, *items: TicketPurchaseItem, **kwargs: t.Any
) -> list[Ticket] | tuple[list[Ticket], t.Any]:
    """One committed checkout of one tier."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        return BatchTicketService(tier.event, tier, buyer, **kwargs).create_batch(list(items))


def written(tier: TicketTier) -> tuple[int, ...]:
    """Everything that a refused checkout must leave as it was."""
    tier.refresh_from_db()
    return (
        Ticket.objects.count(),
        TicketDayMember.objects.count(),
        Payment.objects.count(),
        MembershipRecord.objects.count(),
        tier.quantity_sold,
    )


def refused(
    error: type[Exception], buyer: RevelUser, tier: TicketTier, *items: TicketPurchaseItem, **kwargs: t.Any
) -> t.Any:
    before = written(tier)
    with fake_stripe() as stripe_calls, pytest.raises(error) as caught:
        buy(buyer, tier, *items, **kwargs)
    assert written(tier) == before
    assert not stripe_calls.create.called
    return caught.value


def persons_of(buyer: RevelUser) -> dict[str, Ticket]:
    return {row.email: row.ticket for row in TicketDayMember.objects.filter(ticket__user=buyer)}


def emails_to(*addresses: str) -> list[str]:
    return sorted(to for message in mail.outbox for to in message.to if to in addresses)


# --- What a valid cart writes ---


@pytest.mark.parametrize("method", [PM.FREE, PM.OFFLINE, PM.AT_THE_DOOR, PM.ONLINE])
def test_own_and_two_others(buyer: RevelUser, make_tier: MakeTier, method: str) -> None:
    tier = make_tier(method)
    items = [own(), other(" ANN@Example.org ", "Ann  Other"), other(BEN, "Ben Other")]

    with fake_stripe() as stripe_calls:
        result = buy(buyer, tier, *items)
        if method == PM.ONLINE:
            assert isinstance(result, tuple)
            assert not emails_to(ANN, BEN)  # nothing before the payment
            assert not MembershipRecord.objects.exists()
            assert session_step(buyer, str(result[1])).status_code == 200
            sent = stripe_calls.create.call_args
            assert "Other" not in str(sent) and ANN not in str(sent)
            payment = Payment.objects.filter(user=buyer).first()
            assert payment is not None
            assert pay(payment.stripe_session_id, 3000).status_code == 200

    persons = persons_of(buyer)
    assert set(persons) == {ANN, BEN}
    row = persons[ANN].day_member
    assert (row.full_name, row.state) == ("Ann Other", TicketDayMember.State.WAITING)
    assert [ticket.guest_name for ticket in persons.values()] == ["", ""]
    mine = Ticket.objects.get(user=buyer, day_member__isnull=True)
    assert mine.guest_name == "Bruno Brunoson"
    active = method in (PM.FREE, PM.ONLINE)
    if method == PM.OFFLINE:
        assert not emails_to(ANN, BEN) and not MembershipRecord.objects.exists()
        return
    if method == PM.AT_THE_DOOR:
        active = mine.status == Ticket.TicketStatus.ACTIVE
    # One record for the buyer, none for the others before their check-in; one email per person.
    assert [record.ticket_id for record in MembershipRecord.objects.all()] == ([mine.pk] if active else [])
    assert emails_to(ANN, BEN) == ([ANN, BEN] if active else [])
    if active:
        numbers = [ticket.ticket_number for ticket in Ticket.objects.filter(user=buyer)]
        assert len(set(numbers)) == 3 and None not in numbers


def test_only_others(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()

    buy(buyer, tier, other(ANN), other(BEN))

    assert set(persons_of(buyer)) == {ANN, BEN}
    assert not MembershipRecord.objects.exists()
    assert emails_to(ANN, BEN) == [ANN, BEN]
    buy(buyer, tier, own())  # the buyer's own ticket is still open
    assert MembershipRecord.objects.get().user_id == buyer.pk


def test_the_persons_name_counts_for_required_names(buyer: RevelUser, make_tier: MakeTier, party: Event) -> None:
    party.require_ticket_names = True
    party.save()
    tier = make_tier()

    refused(HttpError, buyer, tier, own(), other(ANN))
    buy(buyer, tier, own(guest_name="Bruno"), other(ANN))

    assert persons_of(buyer)[ANN].guest_name == ""


def test_seats_go_to_the_right_person(
    organization: Organization, party: Event, buyer: RevelUser, make_tier: MakeTier
) -> None:
    venue = Venue.objects.create(organization=organization, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Stalls")
    seats = [
        VenueSeat.objects.create(sector=sector, label=f"A{i}", row_label="A", number=i, adjacency_index=i)
        for i in range(1, 4)
    ]
    party.venue = venue
    party.save()
    tier = make_tier(seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE, venue=venue, sector=sector)

    buy(buyer, tier, other(ANN, seat_id=seats[2].pk), own(seat_id=seats[0].pk), other(BEN, seat_id=seats[1].pk))

    assert persons_of(buyer)[ANN].seat_id == seats[2].pk
    assert persons_of(buyer)[BEN].seat_id == seats[1].pk
    assert Ticket.objects.get(user=buyer, day_member__isnull=True).seat_id == seats[0].pk


def test_refusal_keeps_the_seat_hold(
    organization: Organization, party: Event, buyer: RevelUser, make_tier: MakeTier
) -> None:
    venue = Venue.objects.create(organization=organization, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Stalls")
    seat = VenueSeat.objects.create(sector=sector, label="A1", row_label="A", number=1, adjacency_index=1)
    party.venue = venue
    party.save()
    tier = make_tier(seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE, venue=venue, sector=sector)
    now = timezone.now()
    SeatHold.objects.create(event=party, seat=seat, user=buyer, acquired_at=now, expires_at=now + timedelta(minutes=10))

    refused(DayMemberIsBuyerError, buyer, tier, other(buyer.email, seat_id=seat.pk))

    assert SeatHold.objects.filter(seat=seat, user=buyer).exists()


# --- At most one own ticket ---


def test_second_own_ticket_in_one_cart(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()

    error = refused(DayMemberRequiredError, buyer, tier, own(), other(ANN), own())

    assert (error.tier_id, error.index) == (tier.pk, 2)


def test_second_own_ticket_in_a_second_purchase(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()
    buy(buyer, tier, own())

    error = refused(DayMemberRequiredError, buyer, tier, other(ANN), own())

    assert (error.tier_id, error.index) == (tier.pk, 1)


def test_cancelled_and_erased_tickets_are_not_own(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()
    buy(buyer, tier, own())
    Ticket.objects.filter(user=buyer).update(status=Ticket.TicketStatus.CANCELLED)
    buy(buyer, tier, other(ANN))
    day_member_service.erase_by_token(day_member_service.make_token(TicketDayMember.objects.get()))

    buy(buyer, tier, own())  # neither the cancelled ticket nor the erased person's ticket counts

    assert Ticket.objects.filter(user=buyer, day_member__isnull=True, status="active").count() == 1


def test_a_tier_that_grants_nothing_keeps_several_own_tickets(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(grants_membership_tier=None)

    buy(buyer, tier, own(), own())

    assert Ticket.objects.filter(user=buyer).count() == 2


# --- Where a person is not allowed ---


@pytest.mark.parametrize(
    "fields",
    [
        {"grants_membership_tier": None},
        {"max_tickets_per_user": 1},
        {"grants_membership_tier": None, "people_per_ticket": 2},  # a group tier cannot grant
    ],
)
def test_tier_takes_no_person(buyer: RevelUser, make_tier: MakeTier, fields: dict[str, t.Any]) -> None:
    tier = make_tier(**fields)
    items = [other(ANN), other(BEN)] if "people_per_ticket" in fields else [other(ANN)]

    error = refused(DayMemberNotAllowedError, buyer, tier, *items)

    assert (error.tier_id, error.index) == (tier.pk, 0)


def _lower_limit(tier: TicketTier) -> None:
    TicketTier.objects.filter(pk=tier.pk).update(max_tickets_per_user=1)


def _remove_grant(tier: TicketTier) -> None:
    TicketTier.objects.filter(pk=tier.pk).update(grants_membership_tier=None)


def _remove_confirmation(tier: TicketTier) -> None:
    DayMemberNoticeConfirmation.objects.filter(tier=tier).delete()


@pytest.mark.parametrize("change", [_lower_limit, _remove_grant, _remove_confirmation])
def test_the_locked_tier_decides(buyer: RevelUser, make_tier: MakeTier, change: t.Callable[[TicketTier], None]) -> None:
    """``tier`` is the instance of the page: the change commits after it was read."""
    tier = make_tier()
    service = BatchTicketService(tier.event, tier, buyer)
    change(TicketTier.objects.select_related("event__organization").get(pk=tier.pk))

    with pytest.raises(DayMemberNotAllowedError), TestCase.captureOnCommitCallbacks(execute=True):
        # The eligibility gate is not part of this path, so only the checkout rules answer.
        service.create_batch([other(ANN)])

    assert not Ticket.objects.exists() and not TicketDayMember.objects.exists()


# --- The persons ---


@pytest.mark.parametrize(
    ("error", "emails", "index"),
    [
        (DayMemberIsBuyerError, [ANN, "BRUNO+friend@example.com"], 1),
        (DayMemberDuplicateError, [ANN, BEN, "Ann+x@example.org"], 2),
    ],
)
def test_refused_persons(
    buyer: RevelUser, make_tier: MakeTier, error: type[DayMemberError], emails: list[str], index: int
) -> None:
    tier = make_tier(PM.ONLINE)

    caught = refused(error, buyer, tier, *[other(email) for email in emails])

    assert (caught.tier_id, caught.index) == (tier.pk, index)


def test_index_is_the_position_in_its_group(buyer: RevelUser, make_tier: MakeTier) -> None:
    first, second = make_tier(), make_tier()
    groups = [CartGroup(tier=first, items=[own(), other(ANN)]), CartGroup(tier=second, items=[other(ANN)])]

    with pytest.raises(DayMemberDuplicateError) as caught:
        BatchTicketService(first.event, user=buyer, groups=groups).create_batch()

    assert (caught.value.tier_id, caught.value.index) == (second.pk, 0)
    assert not Ticket.objects.exists()


def test_person_of_an_earlier_purchase_and_declined_address(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()
    buy(buyer, tier, other(ANN))
    refused(DayMemberDuplicateError, buyer, tier, other(ANN))
    day_member_service.erase_by_token(day_member_service.make_token(TicketDayMember.objects.get()))

    refused(DayMemberDeclinedError, buyer, tier, other(ANN))


def test_limit_of_24_hours(buyer: RevelUser, make_tier: MakeTier, settings: t.Any) -> None:
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 1
    tier = make_tier(PM.ONLINE)

    refused(DayMemberLimitError, buyer, tier, other(ANN), other(BEN))


def test_unverified_buyer(buyer: RevelUser, make_tier: MakeTier) -> None:
    buyer.email_verified = False
    buyer.save()

    refused(DayMemberNotAllowedError, buyer, make_tier(), other(ANN))


def test_an_account_of_a_person_changes_nothing(buyer: RevelUser, make_tier: MakeTier) -> None:
    make_person("ann")  # ann@example.com has an account
    tier = make_tier()

    result = buy(buyer, tier, other("ann@example.com"), other(BEN))

    assert [ticket.status for ticket in t.cast(list[Ticket], result)] == ["active", "active"]
    assert emails_to("ann@example.com", BEN) == ["ann@example.com", BEN]
    assert not TicketDayMember.objects.filter(ticket__user__email="ann@example.com").exists()


def test_anonymous_check_does_not_tell_what_the_address_holds(make_tier: MakeTier) -> None:
    """An unconfirmed guest, not paid online: held tickets and declined addresses are the confirmation's matter."""
    guest = RevelUser.objects.create_user(username="g@example.com", email="g@example.com", guest=True)
    tier = make_tier()
    buy(guest, tier, own())
    buy(guest, tier, other(ANN), other(BEN))
    day_member_service.erase_by_token(day_member_service.make_token(TicketDayMember.objects.get(email=BEN)))

    for cart in ([own()], [other(ANN)], [other(BEN)]):
        refused(GuestEmailConfirmationRequired, guest, tier, *cart, unconfirmed_guest=True)
    # What the cart shows on its own is still refused.
    refused(DayMemberIsBuyerError, guest, tier, other("g@example.com"), unconfirmed_guest=True)
    refused(DayMemberRequiredError, guest, tier, own(), own(), unconfirmed_guest=True)
    refused(DayMemberDuplicateError, guest, tier, other(ANN), other(ANN), unconfirmed_guest=True)


def test_unconfirmed_guest_who_pays_online_learns_nothing_about_a_person(make_tier: MakeTier) -> None:
    """Such a cart has no confirmation: a held address passes, a declined one looks like the 24 h limit."""
    guest = RevelUser.objects.create_user(username="g@example.com", email="g@example.com", guest=True)
    tier = make_tier(PM.ONLINE)
    free = make_tier()
    buy(guest, free, other(ANN), other(BEN))
    day_member_service.erase_by_token(day_member_service.make_token(TicketDayMember.objects.get(email=BEN)))

    declined = refused(DayMemberLimitError, guest, tier, other(BEN), unconfirmed_guest=True)
    assert (str(declined), declined.tier_id, declined.index) == (str(DayMemberLimitError()), None, None)
    with fake_stripe():
        buy(guest, tier, other(ANN), unconfirmed_guest=True)
    assert Ticket.objects.filter(tier=tier, day_member__email=ANN).count() == 1


# --- Money, places and limits ---


def test_per_user_limit_counts_all_tickets(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(max_tickets_per_user=2)
    buy(buyer, tier, own())

    refused(HttpError, buyer, tier, other(ANN), other(BEN))


def test_discount_code(organization: Organization, buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(PM.OFFLINE)
    code = DiscountCode.objects.create(
        code="HALF",
        organization=organization,
        discount_type=DiscountCode.DiscountType.PERCENTAGE,
        discount_value=Decimal("50"),
        max_uses_per_user=5,
    )

    refused(DayMemberDuplicateError, buyer, tier, other(ANN), other(ANN), discount_code=code)
    code.refresh_from_db()
    assert code.times_used == 0
    buy(buyer, tier, own(), other(ANN), discount_code=code)

    assert [ticket.price_paid for ticket in Ticket.objects.filter(user=buyer)] == [Decimal("5.00")] * 2


def _invite(event: Event, user: RevelUser, **flags: bool) -> None:
    EventInvitation.objects.create(event=event, user=user, **flags)


def test_purchase_waiver_is_for_the_own_ticket(party: Event, buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(PM.OFFLINE)
    _invite(party, buyer, waives_purchase=True)

    refused(HttpError, buyer, tier, own(), other(ANN))  # as for any cart of two
    buy(buyer, tier, other(ANN))

    ticket = Ticket.objects.get(user=buyer)
    assert (ticket.status, ticket.sale_source) == (Ticket.TicketStatus.PENDING, "checkout")


def test_purchase_waiver_does_not_refuse_a_cart_of_others(party: Event, buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(PM.OFFLINE)
    _invite(party, buyer, waives_purchase=True)

    buy(buyer, tier, other(ANN), other(BEN))

    assert set(Ticket.objects.values_list("status", flat=True)) == {"pending"}


def test_capacity_waiver_is_for_the_own_ticket(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier(total_quantity=1)
    buy(make_person("first"), tier, own())
    _invite(tier.event, buyer, overrides_max_attendees=True)

    refused(HttpError, buyer, tier, other(ANN))
    buy(buyer, tier, own())


def test_buyer_can_use_their_waitlist_offer_for_another_person(
    party: Event, buyer: RevelUser, make_tier: MakeTier
) -> None:
    Event.objects.filter(pk=party.pk).update(max_attendees=1)
    tier = make_tier()
    tier.event.refresh_from_db()
    buy(make_person("first"), tier, own())
    WaitlistOffer.objects.create(
        event=party,
        user=buyer,
        batch_id=uuid4(),
        notified_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
    )

    refused(HttpError, buyer, tier, other(ANN), other(BEN))
    buy(buyer, tier, other(ANN))

    assert WaitlistOffer.objects.get().status == WaitlistOffer.WaitlistOfferStatus.CLAIMED


# --- After the checkout ---


def test_account_erasure_names_no_buyer_on_a_ticket_for_another_person(buyer: RevelUser, make_tier: MakeTier) -> None:
    RevelUser.objects.filter(pk=buyer.pk).update(first_name="Bruno", last_name="Baker")
    buyer.refresh_from_db()
    tickets = t.cast(list[Ticket], buy(buyer, make_tier(), own(), other(ANN)))
    Ticket.objects.update(guest_name="")

    snapshot_holders(buyer, KeptHoldings(ticket_ids=frozenset(x.pk for x in tickets), pass_ids=frozenset()))

    assert Ticket.objects.get(day_member__isnull=False).guest_name == ""
    assert Ticket.objects.get(day_member__isnull=True).guest_name == "Bruno Baker"


def test_cancelled_ticket_loses_the_person(buyer: RevelUser, make_tier: MakeTier) -> None:
    tier = make_tier()
    buy(buyer, tier, other(ANN))
    ticket = Ticket.objects.get(user=buyer)

    ticket.status = Ticket.TicketStatus.CANCELLED
    with TestCase.captureOnCommitCallbacks(execute=True):
        ticket.save()

    row = TicketDayMember.objects.get()
    assert (row.state, row.email, row.full_name) == (TicketDayMember.State.ERASED, "", "")


def _expire(buyer: RevelUser) -> None:
    Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    cleanup_expired_payments()


def _give_up(buyer: RevelUser) -> None:
    stripe_service.cancel_pending_checkout(str(Payment.objects.get().pk), buyer)


@pytest.mark.parametrize("release", [_expire, _give_up])
def test_released_reservation_removes_the_row(
    buyer: RevelUser, make_tier: MakeTier, release: t.Callable[[RevelUser], None]
) -> None:
    tier = make_tier(PM.ONLINE)
    with fake_stripe():
        buy(buyer, tier, other(ANN))
        assert TicketDayMember.objects.exists()
        with TestCase.captureOnCommitCallbacks(execute=True):
            release(buyer)

    assert not TicketDayMember.objects.exists() and not Ticket.objects.exists()
    assert not emails_to(ANN)


def test_box_office_on_a_tier_for_several_people_grants_to_the_holder(
    organization: Organization, party: Event, buyer: RevelUser, make_tier: MakeTier
) -> None:
    venue = Venue.objects.create(organization=organization, name="Hall")
    sector = VenueSector.objects.create(venue=venue, name="Stalls")
    seat = VenueSeat.objects.create(sector=sector, label="A1", row_label="A", number=1, adjacency_index=1)
    party.venue = venue
    party.save()
    tier = make_tier(
        PM.AT_THE_DOOR,
        venue=venue,
        sector=sector,
        seat_assignment_mode=TicketTier.SeatAssignmentMode.USER_CHOICE,
    )

    ticket = box_office.sell(party, tier, seat_id=seat.pk, payment_method=PM.AT_THE_DOOR, recipient=buyer)

    assert MembershipRecord.objects.get(ticket=ticket).user_id == buyer.pk
    assert not TicketDayMember.objects.exists()
