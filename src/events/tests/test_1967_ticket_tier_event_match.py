"""A ticket's tier must belong to the ticket's event (#1967): model clean() and the composite FK."""

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction

from accounts.models import RevelUser
from events.models import Event, Ticket, TicketTier

pytestmark = pytest.mark.django_db


@pytest.fixture
def other_tier(public_event: Event) -> TicketTier:
    """A tier of a different event than the ``event`` fixture."""
    return TicketTier.objects.create(event=public_event, name="Other")


def _mismatched(event: Event, user: RevelUser, tier: TicketTier) -> Ticket:
    return Ticket(event=event, user=user, tier=tier, guest_name="x")


def _check_now() -> None:
    """Fire the deferred FK inside the test transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ticket_tier_event_match IMMEDIATE")


def test_clean_rejects_tier_of_another_event(event: Event, member_user: RevelUser, other_tier: TicketTier) -> None:
    with pytest.raises(ValidationError) as exc:
        _mismatched(event, member_user, other_tier).clean()
    assert "tier" in exc.value.message_dict


def test_clean_accepts_matching_tier(ticket: Ticket) -> None:
    ticket.clean()


def test_save_rejects_mismatch_with_validation_error(
    event: Event, member_user: RevelUser, other_tier: TicketTier
) -> None:
    with pytest.raises(ValidationError):
        _mismatched(event, member_user, other_tier).save()


def test_db_rejects_mismatched_insert(event: Event, member_user: RevelUser, other_tier: TicketTier) -> None:
    """bulk_create skips clean(): only the database stands in the way."""
    Ticket.objects.bulk_create([_mismatched(event, member_user, other_tier)])
    with pytest.raises(IntegrityError):
        _check_now()


def test_db_rejects_update_of_tier(ticket: Ticket, other_tier: TicketTier) -> None:
    Ticket.objects.filter(pk=ticket.pk).update(tier=other_tier)
    with pytest.raises(IntegrityError):
        _check_now()


def test_db_rejects_update_of_event(ticket: Ticket, public_event: Event) -> None:
    Ticket.objects.filter(pk=ticket.pk).update(event=public_event)
    with pytest.raises(IntegrityError):
        _check_now()


def test_matching_ticket_passes_the_constraint(ticket: Ticket) -> None:
    _check_now()


@pytest.mark.django_db(transaction=True)
def test_deferred_fk_fails_at_commit(event: Event, member_user: RevelUser, other_tier: TicketTier) -> None:
    """Deferred: the error surfaces when the transaction commits."""
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Ticket.objects.bulk_create([_mismatched(event, member_user, other_tier)])


def test_deleting_a_tier_with_tickets_still_works(ticket: Ticket) -> None:
    ticket.tier.delete()
    assert not Ticket.objects.filter(pk=ticket.pk).exists()
    _check_now()


def test_deleting_an_event_with_tickets_still_works(ticket: Ticket) -> None:
    ticket.event.delete()
    assert not Ticket.objects.filter(pk=ticket.pk).exists()
    _check_now()
