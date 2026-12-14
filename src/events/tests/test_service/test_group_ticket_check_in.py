"""Group tickets (#1770): a check-in of a PENDING member confirms the group and checks in only that person."""

import typing as t
from decimal import Decimal
from unittest.mock import patch

import pytest
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier
from events.service import check_in_service, ticket_group
from events.service.check_in_service import check_in_ticket
from events.service.ticket_service import confirm_ticket_payment
from events.tests.test_service.group_ticket_helpers import (
    PRICE,
    buy_group,
    lead_and_companions,
    make_event,
    make_tier,
)

pytestmark = pytest.mark.django_db

ZERO = Decimal("0.00")


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


def _status_by_id(tickets: list[Ticket]) -> dict[object, str]:
    return dict(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("pk", "status"))


@pytest.mark.parametrize("scan", ["lead", "companion"])
def test_scanning_a_pending_member_confirms_the_group_and_checks_in_only_that_person(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, scan: str
) -> None:
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
    lead, companions = lead_and_companions(tickets)
    scanned = lead if scan == "lead" else companions[1]
    assert {tk.status for tk in tickets} == {Ticket.TicketStatus.PENDING}

    result = check_in_ticket(event, scanned.pk, organization_owner_user)

    assert result.pk == scanned.pk
    expected = {tk.pk: Ticket.TicketStatus.ACTIVE for tk in tickets}
    expected[scanned.pk] = Ticket.TicketStatus.CHECKED_IN
    assert _status_by_id(tickets) == expected
    assert Ticket.objects.get(pk=lead.pk).price_paid == PRICE
    assert {Ticket.objects.get(pk=c.pk).price_paid for c in companions} == {ZERO}
    assert Ticket.objects.filter(group_id=lead.pk, checked_in_at__isnull=False).count() == 1


def test_a_pwyc_price_typed_at_the_door_lands_on_the_lead(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=lead.pk).update(price_paid=None)

    check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("12.50"))

    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("12.50")
    assert Ticket.objects.get(pk=companions[0].pk).price_paid == ZERO
    assert Ticket.objects.get(pk=lead.pk).status == Ticket.TicketStatus.ACTIVE


def test_an_active_group_checks_in_one_person_at_a_time(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.FREE, price=Decimal("0.00")), member_user)
    lead, companions = lead_and_companions(tickets)

    check_in_ticket(event, companions[0].pk, organization_owner_user)

    states = _status_by_id(tickets)
    assert states[companions[0].pk] == Ticket.TicketStatus.CHECKED_IN
    assert [s for pk, s in states.items() if pk != companions[0].pk] == [Ticket.TicketStatus.ACTIVE] * 2


def test_at_the_door_group_counts_as_paid_when_only_a_companion_checks_in(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """At the door, payment is the check-in; the lead (who carries the price) may not be the one who came."""
    from events.service.offline_payment_state import is_offline_paid, offline_paid_q

    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.AT_THE_DOOR), member_user)
    lead, companions = lead_and_companions(tickets)
    assert not is_offline_paid(lead)
    assert not Ticket.objects.filter(offline_paid_q(), pk=lead.pk).exists()

    check_in_ticket(event, companions[0].pk, organization_owner_user)
    lead.refresh_from_db()

    assert lead.status == Ticket.TicketStatus.ACTIVE
    assert is_offline_paid(lead)
    assert Ticket.objects.filter(offline_paid_q(), pk=lead.pk).exists()


def test_a_typed_price_on_an_active_companion_goes_to_the_lead(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """The money is the lead's: a price typed on a companion is written on the lead, never twice."""
    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))

    check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("10.00"))

    companion = Ticket.objects.get(pk=companions[0].pk)
    assert (companion.price_paid, companion.status) == (ZERO, Ticket.TicketStatus.CHECKED_IN)
    lead_row = Ticket.objects.get(pk=lead.pk)
    assert (lead_row.price_paid, lead_row.status) == (Decimal("10.00"), Ticket.TicketStatus.ACTIVE)


def test_a_scan_that_read_a_pending_member_but_lost_the_confirm_race_still_checks_in(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Another scanner confirms the group between this scan's read and its locks: no 409, just a check-in."""
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
    lead, companions = lead_and_companions(tickets)
    real_open = check_in_service._ensure_check_in_open

    def other_scanner_confirms_first(*args: object, **kwargs: object) -> None:
        real_open(*args, **kwargs)  # type: ignore[arg-type]
        confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))

    with patch.object(check_in_service, "_ensure_check_in_open", side_effect=other_scanner_confirms_first):
        result = check_in_ticket(event, companions[1].pk, organization_owner_user)

    assert result.pk == companions[1].pk
    expected = {tk.pk: Ticket.TicketStatus.ACTIVE for tk in tickets}
    expected[companions[1].pk] = Ticket.TicketStatus.CHECKED_IN
    assert _status_by_id(tickets) == expected


def test_the_first_door_price_of_a_group_wins(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """A typed door price is the group total (owner decision): later scans may repeat it, not change it."""
    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))
    check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("10.00"))

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, companions[1].pk, organization_owner_user, price_paid=Decimal("3.00"))

    assert info.value.status_code == 409
    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("10.00")
    assert Ticket.objects.get(pk=companions[1].pk).status == Ticket.TicketStatus.ACTIVE
    check_in_ticket(event, companions[1].pk, organization_owner_user, price_paid=Decimal("10.00"))
    assert Ticket.objects.get(pk=companions[1].pk).status == Ticket.TicketStatus.CHECKED_IN


def test_a_member_whose_lead_is_gone_is_not_checked_in(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Without its lead a companion has no money to check in against: 404, and nothing is written on it."""
    from django.http import Http404

    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))
    Ticket.objects.filter(pk=lead.pk).delete()

    with pytest.raises(Http404):
        check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("10.00"))

    companion = Ticket.objects.get(pk=companions[0].pk)
    assert (companion.price_paid, companion.status) == (ZERO, Ticket.TicketStatus.ACTIVE)


def test_a_scan_reports_the_group_price_another_scan_recorded_while_it_waited(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """The scan read the lead before the lock; a companion's scan recorded a new door price meanwhile (#1770)."""
    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    lead, _companions = lead_and_companions(buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00")))
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))
    lock_group = ticket_group.lock_group

    def companion_scan_commits_first(ticket: Ticket) -> t.Any:
        Ticket.objects.filter(pk=lead.pk).update(price_paid=Decimal("12.50"))
        return lock_group(ticket)

    with patch.object(ticket_group, "lock_group", side_effect=companion_scan_commits_first):
        checked_in = check_in_ticket(event, lead.pk, organization_owner_user)

    assert checked_in.price_paid == Decimal("12.50")
    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("12.50")


@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.AT_THE_DOOR, TicketTier.PaymentMethod.OFFLINE])
def test_a_companion_check_in_needs_the_group_total_while_the_lead_has_no_price(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, method: TicketTier.PaymentMethod
) -> None:
    """A companion's own 0.00 is not the group's price: without one on the lead, the scan must send it."""
    tier = make_tier(event, method, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00"))
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(group_id=lead.pk).update(status=Ticket.TicketStatus.ACTIVE)
    Ticket.objects.filter(pk=lead.pk).update(price_paid=None)

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert info.value.status_code == 400
    assert str(info.value) == "The group total is required: this group has no recorded price yet."
    assert Ticket.objects.get(pk=companions[0].pk).status == Ticket.TicketStatus.ACTIVE
    check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("12.00"))
    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("12.00")
    check_in_ticket(event, companions[1].pk, organization_owner_user)  # the group has a price now
    assert Ticket.objects.get(pk=companions[1].pk).status == Ticket.TicketStatus.CHECKED_IN


def test_a_companion_of_an_unconfirmed_group_needs_the_group_total(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Unconfirming clears the lead's typed price; a companion's scan must not confirm the group without one."""
    from events.service.ticket_service import unconfirm_ticket_payment

    tier = make_tier(
        event, TicketTier.PaymentMethod.OFFLINE, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    lead, companions = lead_and_companions(buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00")))
    confirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))
    unconfirm_ticket_payment(Ticket.objects.select_related("tier").get(pk=lead.pk))
    assert Ticket.objects.get(pk=lead.pk).price_paid is None

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert info.value.status_code == 400
    assert str(info.value) == "The group total is required: this group has no recorded price yet."  # before the confirm
    assert set(Ticket.objects.filter(group_id=lead.pk).values_list("status", flat=True)) == {
        Ticket.TicketStatus.PENDING
    }


def test_a_member_card_of_a_group_buyer_only_reports(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, organization: Organization
) -> None:
    """The card checks in only a holder of exactly one ticket; a group buyer holds several (#1770)."""
    from events.models import OrganizationMember
    from events.service.member_scan_service import scan_member_code

    tier = make_tier(
        event, TicketTier.PaymentMethod.AT_THE_DOOR, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00")
    )
    tickets = buy_group(event, tier, member_user, pwyc_amount=Decimal("5.00"))
    member = OrganizationMember.objects.create(organization=organization, user=member_user)

    result = scan_member_code(event, f"{OrganizationMember.QR_PREFIX}{member.pk}", organization_owner_user)

    assert result.checked_in is None
    assert len(result.tickets) == len(tickets)
    assert {tk.status for tk in Ticket.objects.filter(group_id=tickets[0].group_id)} == {Ticket.TicketStatus.ACTIVE}
