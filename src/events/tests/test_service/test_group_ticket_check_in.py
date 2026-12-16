"""Group tickets (#1770): a group is one ticket at the door. A scan of any member checks in the whole group."""

import typing as t
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db.models.signals import post_save
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, Organization, Ticket, TicketTier
from events.service import check_in_service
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
CHECKED_IN = Ticket.TicketStatus.CHECKED_IN
ACTIVE = Ticket.TicketStatus.ACTIVE


@pytest.fixture
def event(organization: Organization) -> Event:
    return make_event(organization)


def _status_by_id(tickets: list[Ticket]) -> dict[object, str]:
    return dict(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("pk", "status"))


def _pwyc_tier(event: Event, method: TicketTier.PaymentMethod = TicketTier.PaymentMethod.OFFLINE) -> TicketTier:
    return make_tier(event, method, price_type=TicketTier.PriceType.PWYC, pwyc_min=Decimal("5.00"))


def _active_free_group(event: Event, user: RevelUser) -> list[Ticket]:
    return buy_group(event, make_tier(event, TicketTier.PaymentMethod.FREE, price=Decimal("0.00")), user)


@pytest.mark.parametrize("scan", ["lead", "companion"])
def test_a_scan_of_any_member_checks_in_the_whole_group(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, scan: str
) -> None:
    tickets = _active_free_group(event, member_user)
    lead, companions = lead_and_companions(tickets)
    scanned = lead if scan == "lead" else companions[1]
    saves: list[Ticket] = []

    def record(sender: object, instance: Ticket, **kwargs: object) -> None:
        saves.append(instance)

    post_save.connect(record, sender=Ticket, dispatch_uid="t2-record")
    try:
        result = check_in_ticket(event, scanned.pk, organization_owner_user)
    finally:
        post_save.disconnect(sender=Ticket, dispatch_uid="t2-record")

    assert result.pk == lead.pk  # the response is the lead, whatever member was scanned
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}
    rows = Ticket.objects.filter(group_id=lead.pk)
    assert {r.checked_in_by_id for r in rows} == {organization_owner_user.pk}
    assert all(r.checked_in_at is not None for r in rows)
    assert len({r.checked_in_at for r in rows}) == 1
    assert [s.pk for s in saves] == [lead.pk]  # one post_save for the group, not N


@pytest.mark.parametrize("first", ["lead", "companion"])
@pytest.mark.parametrize("second", ["lead", "companion"])
def test_a_second_scan_says_the_group_was_checked_in_with_its_size(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, first: str, second: str
) -> None:
    lead, companions = lead_and_companions(_active_free_group(event, member_user))
    pick = {"lead": lead, "companion": companions[0]}
    check_in_ticket(event, pick[first].pk, organization_owner_user)

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, pick[second].pk, organization_owner_user)

    assert info.value.status_code == 400
    message = str(info.value)
    assert message.startswith("This group ticket was already checked in at ")
    assert message.endswith("(3 people).")


def test_a_single_ticket_keeps_its_own_already_checked_in_message(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tier = make_tier(event, TicketTier.PaymentMethod.FREE, size=1, price=Decimal("0.00"))
    (ticket,) = buy_group(event, tier, member_user)
    check_in_ticket(event, ticket.pk, organization_owner_user)

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, ticket.pk, organization_owner_user)

    assert str(info.value) == "This ticket has already been checked in."


@pytest.mark.parametrize("scan", ["lead", "companion"])
def test_a_pending_offline_group_is_confirmed_and_checked_in_in_one_go(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, scan: str
) -> None:
    tickets = buy_group(event, make_tier(event, TicketTier.PaymentMethod.OFFLINE), member_user)
    lead, companions = lead_and_companions(tickets)
    assert {tk.status for tk in tickets} == {Ticket.TicketStatus.PENDING}

    with patch("webhooks.service.org_events.emit_tickets_sold") as emit:
        result = check_in_ticket(event, (lead if scan == "lead" else companions[0]).pk, organization_owner_user)

    assert result.pk == lead.pk
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}
    assert Ticket.objects.get(pk=lead.pk).price_paid == PRICE
    assert {Ticket.objects.get(pk=c.pk).price_paid for c in companions} == {ZERO}
    emit.assert_called_once()  # the confirm announced the sale; the check-in did not announce it again
    announced = emit.call_args.args[0]
    assert announced[0].pk == lead.pk


@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.AT_THE_DOOR, TicketTier.PaymentMethod.OFFLINE])
def test_a_pwyc_door_price_is_the_group_total_and_lands_on_the_lead_once(
    event: Event,
    member_user: RevelUser,
    organization_owner_user: RevelUser,
    organization: Organization,
    method: TicketTier.PaymentMethod,
) -> None:
    from events.service.revenue_aggregation import ReportScope, event_financials

    tickets = buy_group(event, _pwyc_tier(event, method), member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=lead.pk).update(price_paid=None)

    check_in_ticket(event, companions[0].pk, organization_owner_user, price_paid=Decimal("12.50"))

    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("12.50")
    assert {Ticket.objects.get(pk=c.pk).price_paid for c in companions} == {ZERO}
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}
    scope = ReportScope(org=organization, event_id=None, date_from=date(2000, 1, 1), date_to=date(2100, 1, 1))
    financials = event_financials(event, scope)
    assert [(cf.currency, cf.gross) for cf in financials.by_currency] == [("EUR", Decimal("12.50"))]


@pytest.mark.parametrize("method", [TicketTier.PaymentMethod.AT_THE_DOOR, TicketTier.PaymentMethod.OFFLINE])
def test_a_pwyc_group_without_a_recorded_or_typed_price_gets_the_single_ticket_400(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, method: TicketTier.PaymentMethod
) -> None:
    tickets = buy_group(event, _pwyc_tier(event, method), member_user, pwyc_amount=Decimal("5.00"))
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=lead.pk).update(price_paid=None)

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert info.value.status_code == 400
    assert str(info.value) == "Price paid is required for Pay What You Can tickets without a recorded payment."
    assert CHECKED_IN not in set(_status_by_id(tickets).values())


def test_a_pwyc_group_with_a_recorded_price_checks_in_without_a_typed_one(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tickets = buy_group(
        event, _pwyc_tier(event, TicketTier.PaymentMethod.AT_THE_DOOR), member_user, pwyc_amount=Decimal("9.00")
    )
    lead, companions = lead_and_companions(tickets)

    check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("9.00")
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}


def test_a_cancelled_companion_stays_cancelled(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tickets = _active_free_group(event, member_user)
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=companions[0].pk).update(status=Ticket.TicketStatus.CANCELLED)

    check_in_ticket(event, lead.pk, organization_owner_user)

    states = _status_by_id(tickets)
    assert states[companions[0].pk] == Ticket.TicketStatus.CANCELLED
    assert states[lead.pk] == CHECKED_IN
    assert states[companions[1].pk] == CHECKED_IN
    assert Ticket.objects.get(pk=companions[0].pk).checked_in_at is None


def test_a_cancelled_companion_scanned_alone_is_refused(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    tickets = _active_free_group(event, member_user)
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=companions[0].pk).update(status=Ticket.TicketStatus.CANCELLED)

    with pytest.raises(HttpError) as info:
        check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert str(info.value) == "This ticket has been cancelled."
    assert Ticket.objects.get(pk=lead.pk).status == ACTIVE


def test_a_scan_that_lost_the_confirm_race_still_checks_in_the_group(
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

    assert result.pk == lead.pk
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}


def test_a_member_whose_lead_is_gone_is_not_checked_in(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """Without its lead a companion has no money to check in against: 404, and nothing is written on it."""
    from django.http import Http404

    tickets = _active_free_group(event, member_user)
    lead, companions = lead_and_companions(tickets)
    Ticket.objects.filter(pk=lead.pk).delete()

    with pytest.raises(Http404):
        check_in_ticket(event, companions[0].pk, organization_owner_user)

    assert Ticket.objects.get(pk=companions[0].pk).status == ACTIVE


def test_a_scan_reports_the_price_another_scan_recorded_while_it_waited(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser
) -> None:
    """The scan read the lead before the lock; another scan recorded a new door price meanwhile (#1770)."""
    from events.service import ticket_group

    lead, _companions = lead_and_companions(
        buy_group(event, _pwyc_tier(event, TicketTier.PaymentMethod.AT_THE_DOOR), member_user, Decimal("5.00"))
    )
    lock_group = ticket_group.lock_group

    def other_scan_commits_first(ticket: Ticket) -> t.Any:
        Ticket.objects.filter(pk=lead.pk).update(price_paid=Decimal("12.50"))
        return lock_group(ticket)

    with patch.object(ticket_group, "lock_group", side_effect=other_scan_commits_first):
        checked_in = check_in_ticket(event, lead.pk, organization_owner_user)

    assert checked_in.price_paid == Decimal("12.50")
    assert Ticket.objects.get(pk=lead.pk).price_paid == Decimal("12.50")


def test_a_member_card_of_a_group_buyer_checks_in_the_group(
    event: Event, member_user: RevelUser, organization_owner_user: RevelUser, organization: Organization
) -> None:
    """A group buyer holds one user-facing ticket, so the card scan checks in the whole group (#1770)."""
    from events.models import OrganizationMember
    from events.service.member_scan_service import scan_member_code

    tickets = _active_free_group(event, member_user)
    member = OrganizationMember.objects.create(organization=organization, user=member_user)

    result = scan_member_code(event, f"{OrganizationMember.QR_PREFIX}{member.pk}", organization_owner_user)

    assert result.checked_in is not None
    assert result.checked_in.pk == lead_and_companions(tickets)[0].pk
    assert len(result.tickets) == 1
    assert _status_by_id(tickets) == {tk.pk: CHECKED_IN for tk in tickets}
