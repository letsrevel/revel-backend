"""How long the checkbox answers live: abandoned checkouts, and the copy on the member register (#2071)."""

import typing as t
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from conftest import RevelUserFactory
from events.models import (
    CheckboxAcceptance,
    Event,
    EventRSVP,
    MembershipRecord,
    MembershipTier,
    Organization,
    Payment,
    Ticket,
    TicketTier,
)
from events.schema import TicketPurchaseItem
from events.schema.checkbox import CheckboxAnswerInput
from events.service import (
    checkbox_cleanup,
    checkbox_service,
    day_membership_service,
    pending_checkout,
    ticket_service,
    ticket_tier_deletion_service,
)
from events.service.batch_ticket_service import BatchTicketService, CartGroup
from events.tasks.payments import cleanup_expired_payments
from events.utils.checkboxes import checkbox_id

pytestmark = pytest.mark.django_db

RULES = "I accept the rules."
PHOTOS = "Send me the photos."
FIRST = "I am a student."
SECOND = "I bring my own cup."


def _box(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"text": text, "required": required}


@pytest.fixture
def event(public_event: Event, organization: Organization) -> Event:
    organization.stripe_account_id = "acct_test123"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.save()
    public_event.max_tickets_per_user = None
    public_event.max_attendees = 100
    public_event.checkboxes = [_box(RULES), _box(PHOTOS, False)]
    public_event.save()
    return public_event


@pytest.fixture
def buyer(revel_user_factory: RevelUserFactory) -> RevelUser:
    return revel_user_factory(username="buyer@example.com", email="buyer@example.com")


@pytest.fixture
def day_membership(organization: Organization) -> MembershipTier:
    return MembershipTier.objects.create(organization=organization, name="Day", kind=MembershipTier.Kind.TEMPORARY)


def _tier(
    event: Event, text: str, method: str = TicketTier.PaymentMethod.FREE, grants: MembershipTier | None = None
) -> TicketTier:
    fields: dict[str, t.Any] = {}
    if grants is not None:
        fields = {"grants_membership_tier": grants, "max_tickets_per_user": 1}
    return TicketTier.objects.create(
        event=event,
        name=f"T-{uuid.uuid4().hex[:8]}",
        price=Decimal("0") if method == TicketTier.PaymentMethod.FREE else Decimal("50"),
        currency="EUR",
        total_quantity=50,
        payment_method=method,
        checkboxes=[_box(text)],
        **fields,
    )


def _buy(event: Event, user: RevelUser, tiers: list[TicketTier], *, photos: bool = False) -> list[Ticket]:
    """One purchase of one ticket per tier; the optional event box is refused unless ``photos``."""

    def tick(text: str, accepted: bool = True) -> CheckboxAnswerInput:
        return CheckboxAnswerInput(id=checkbox_id(text), accepted=accepted)

    groups = [
        CartGroup(tier=tier, items=[TicketPurchaseItem(guest_name="G")], checkboxes=[tick(tier.checkboxes[0]["text"])])
        for tier in tiers
    ]
    BatchTicketService(
        event, user=user, groups=groups, checkbox_answers=[tick(RULES), tick(PHOTOS, photos)]
    ).create_batch()
    return [Ticket.objects.get(user=user, tier=tier) for tier in tiers]


# ---- abandoned checkouts ----


def _expire_task(user: RevelUser, tickets: list[Ticket]) -> None:
    Payment.objects.filter(ticket__in=tickets).update(expires_at=timezone.now() - timedelta(minutes=1))
    cleanup_expired_payments()


def _expire_batch(user: RevelUser, tickets: list[Ticket]) -> None:
    pending_checkout._cleanup_expired_batch(Payment.objects.filter(ticket=tickets[0]).get())


def _buyer_cancels(user: RevelUser, tickets: list[Ticket]) -> None:
    pending_checkout.cancel_pending_checkout(str(Payment.objects.get(ticket=tickets[0]).pk), user)


def _admin_deletes(user: RevelUser, tickets: list[Ticket]) -> None:
    ticket_service.delete_tickets(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]))


def _tier_deleted(user: RevelUser, tickets: list[Ticket]) -> None:
    for ticket in tickets:
        ticket_tier_deletion_service.delete_ticket_tier(ticket.tier)


@pytest.mark.parametrize("abandon", [_expire_task, _expire_batch, _buyer_cancels, _admin_deletes, _tier_deleted])
def test_abandoned_checkout_takes_its_answers(
    event: Event, buyer: RevelUser, abandon: t.Callable[[RevelUser, list[Ticket]], None]
) -> None:
    tickets = _buy(event, buyer, [_tier(event, FIRST, TicketTier.PaymentMethod.ONLINE)])
    assert tickets[0].status == Ticket.TicketStatus.PENDING
    kept = _buy(event, buyer, [_tier(event, SECOND)])[0]

    abandon(buyer, tickets)

    assert not Ticket.objects.filter(pk=tickets[0].pk).exists()
    assert list(CheckboxAcceptance.objects.values_list("pk", flat=True)) == [kept.checkbox_acceptance_id]


def test_row_stays_while_another_ticket_points_at_it(event: Event, buyer: RevelUser) -> None:
    tiers = [_tier(event, text, TicketTier.PaymentMethod.OFFLINE) for text in (FIRST, SECOND)]
    first, second = _buy(event, buyer, tiers)

    _admin_deletes(buyer, [first])
    assert CheckboxAcceptance.objects.get().pk == second.checkbox_acceptance_id

    _admin_deletes(buyer, [second])
    assert not CheckboxAcceptance.objects.exists()


def test_deleting_an_issued_ticket_keeps_the_row(event: Event, buyer: RevelUser) -> None:
    ticket = _buy(event, buyer, [_tier(event, FIRST)])[0]

    _admin_deletes(buyer, [ticket])

    assert CheckboxAcceptance.objects.count() == 1


def test_orphan_delete_keeps_rsvp_rows_and_asks_nothing_without_ids(event: Event, buyer: RevelUser) -> None:
    rsvp = EventRSVP.objects.create(event=event, user=buyer, status=EventRSVP.RsvpStatus.YES)
    scope = checkbox_service.CheckboxScope(event_id=event.pk, boxes=[_box(RULES)])
    answered = checkbox_service.AnsweredList([CheckboxAnswerInput(id=checkbox_id(RULES), accepted=True)], [scope])
    row = checkbox_service.record_acceptance(buyer, checkbox_service.check_answers([answered]), event=event, rsvp=rsvp)
    assert row is not None

    checkbox_cleanup.delete_orphaned_acceptances([row.pk])
    with CaptureQueriesContext(connection) as queries:
        checkbox_cleanup.delete_orphaned_acceptances([None])

    assert CheckboxAcceptance.objects.filter(pk=row.pk).exists()
    assert len(queries) == 0


# ---- the copy on the member register ----


def _copied(record: MembershipRecord) -> list[tuple[str, bool]]:
    return [(e["text"], e["accepted"]) for e in record.accepted_checkboxes]


def test_each_entry_copies_the_event_boxes_and_its_own_tier_only(
    event: Event, buyer: RevelUser, day_membership: MembershipTier
) -> None:
    tiers = [_tier(event, text, grants=day_membership) for text in (FIRST, SECOND)]

    tickets = _buy(event, buyer, tiers)

    answered_at = CheckboxAcceptance.objects.get().answered_at.isoformat()
    for ticket, text in zip(tickets, (FIRST, SECOND), strict=True):
        record = MembershipRecord.objects.get(ticket=ticket)
        # The refused optional box does not read as accepted.
        assert _copied(record) == [(RULES, True), (PHOTOS, False), (text, True)]
        assert {e["answered_at"] for e in record.accepted_checkboxes} == {answered_at}
        assert all("accepted_via" not in e for e in record.accepted_checkboxes)
        assert record.accepted_at is None and record.questionnaire_name == ""


def test_later_confirmation_copies_the_answers_and_a_reopen_keeps_them(
    event: Event, buyer: RevelUser, day_membership: MembershipTier
) -> None:
    """The ``post_save`` path: the offline payment is confirmed after the purchase."""
    tier = _tier(event, FIRST, TicketTier.PaymentMethod.OFFLINE, grants=day_membership)
    ticket = _buy(event, buyer, [tier], photos=True)[0]
    assert not MembershipRecord.objects.exists()

    ticket = ticket_service.confirm_ticket_payment(ticket)

    record = MembershipRecord.objects.get(ticket=ticket)
    expected = [(RULES, True), (PHOTOS, True), (FIRST, True)]
    assert _copied(record) == expected

    record.ended_reason = MembershipRecord.EndedReason.REVOKED
    record.save(update_fields=["ended_reason"])
    CheckboxAcceptance.objects.update(answers=[])
    day_membership_service.on_ticket_status_change(Ticket.objects.get(pk=ticket.pk), Ticket.TicketStatus.PENDING)
    reopened = MembershipRecord.objects.get(pk=record.pk)
    assert reopened.ended_reason is None
    assert _copied(reopened) == expected


def test_bulk_confirmation_queries_do_not_grow_with_the_tickets(
    event: Event, buyer: RevelUser, day_membership: MembershipTier
) -> None:
    def confirm(n: int) -> int:
        tiers = [_tier(event, FIRST, TicketTier.PaymentMethod.OFFLINE, grants=day_membership) for _ in range(n)]
        ids = [tk.pk for tk in _buy(event, buyer, tiers)]
        Ticket.objects.filter(pk__in=ids).update(status=Ticket.TicketStatus.ACTIVE)
        tickets = list(Ticket.objects.filter(pk__in=ids).select_related("user"))
        with CaptureQueriesContext(connection) as queries:
            day_membership_service.on_tickets_issued(tickets, old_status=Ticket.TicketStatus.PENDING)
        assert [_copied(r)[-1] for r in MembershipRecord.objects.filter(ticket_id__in=ids)] == [(FIRST, True)] * n
        return len(queries)

    assert confirm(1) == confirm(3)


@pytest.mark.parametrize("gone", ["account", "ticket", "event"])
def test_register_copy_is_a_real_copy(
    event: Event, buyer: RevelUser, day_membership: MembershipTier, gone: str
) -> None:
    ticket = _buy(event, buyer, [_tier(event, FIRST, grants=day_membership)])[0]
    record = MembershipRecord.objects.get(ticket=ticket)
    stored = record.accepted_checkboxes
    assert stored

    if gone == "account":
        delete_user_account(str(buyer.pk), force_full_delete=True)
        assert not RevelUser.objects.filter(pk=buyer.pk).exists()
    elif gone == "ticket":
        ticket.delete()
        CheckboxAcceptance.objects.all().delete()
    else:
        event.delete()
    if gone != "ticket":
        assert not CheckboxAcceptance.objects.exists()

    record.refresh_from_db()
    assert record.accepted_checkboxes == stored
