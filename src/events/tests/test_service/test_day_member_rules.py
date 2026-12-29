"""The rules for the person of a ticket (#2072): the pure cleaning and the per-buyer checks."""

from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import RevelUser
from events.day_member_errors import (
    DayMemberDeclinedError,
    DayMemberDuplicateError,
    DayMemberIsBuyerError,
    DayMemberLimitError,
    DayMemberNotAllowedError,
)
from events.models import Event, Ticket, TicketDayMember, TicketTier
from events.service import day_member_rules as rules
from events.service import day_member_service

pytestmark = pytest.mark.django_db

TIER_ID = uuid4()


@pytest.fixture
def buyer(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="buyer", email="buy.er@gmail.com", password="pass", email_verified=True
    )


@pytest.fixture
def held(event: Event, buyer: RevelUser, event_ticket_tier: TicketTier) -> Ticket:
    ticket = Ticket.objects.create(event=event, user=buyer, tier=event_ticket_tier)
    day_member_service.set_person(ticket, "Held Person", "held@example.org")
    return ticket


def _people(*emails: str) -> list[rules.PersonPosition]:
    return [rules.PersonPosition(TIER_ID, index, email) for index, email in enumerate(emails)]


def test_clean_person_normalizes_name_and_address() -> None:
    assert rules.clean_person("  Ada   Lovelace ", " Ada@Example.ORG ") == ("Ada Lovelace", "ada@example.org")


def test_clean_person_refuses_a_link_as_name() -> None:
    with pytest.raises(ValueError):
        rules.clean_person("www.example.com", "a@example.org")


@pytest.mark.parametrize("own", ["buy.er@gmail.com", "BUY.ER@Gmail.com", "buyer+friend@gmail.com"])
def test_own_address_is_refused(event: Event, buyer: RevelUser, own: str) -> None:
    with pytest.raises(DayMemberIsBuyerError) as caught:
        rules.check_persons(buyer, event, _people("other@example.org", own))

    assert (caught.value.tier_id, caught.value.index) == (TIER_ID, 1)


def test_same_address_twice_in_a_cart(event: Event, buyer: RevelUser) -> None:
    with pytest.raises(DayMemberDuplicateError) as caught:
        rules.check_persons(buyer, event, _people("a@example.org", "b@example.org", "A@example.org"))

    assert caught.value.index == 2


def test_address_already_on_a_ticket(event: Event, buyer: RevelUser, held: Ticket) -> None:
    with pytest.raises(DayMemberDuplicateError):
        rules.check_persons(buyer, event, _people("Held@example.org"))


def test_the_replaced_ticket_and_cancelled_tickets_do_not_count(event: Event, buyer: RevelUser, held: Ticket) -> None:
    rules.check_persons(buyer, event, _people("held@example.org"), exclude_ticket_id=held.pk)

    Ticket.objects.filter(pk=held.pk).update(status=Ticket.TicketStatus.CANCELLED)
    rules.check_persons(buyer, event, _people("held@example.org"))


def test_declined_address(event: Event, buyer: RevelUser, held: Ticket) -> None:
    day_member_service.erase(TicketDayMember.objects.get(ticket=held), TicketDayMember.ErasedReason.PERSON)

    with pytest.raises(DayMemberDeclinedError):
        rules.check_persons(buyer, event, _people("held@example.org"))


def test_daily_limit_names_no_position(event: Event, buyer: RevelUser, settings: pytest.FixtureRequest) -> None:
    settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY = 1  # type: ignore[attr-defined]

    with pytest.raises(DayMemberLimitError) as caught:
        rules.check_persons(buyer, event, _people("a@example.org", "b@example.org"))

    assert caught.value.index is None


def test_unverified_account_cannot_enter_a_person(event: Event, buyer: RevelUser) -> None:
    buyer.email_verified = False

    with pytest.raises(DayMemberNotAllowedError, match="Verify your email"):
        rules.check_persons(buyer, event, _people("a@example.org"))

    rules.check_persons(buyer, event, [])  # no person, no rule


def test_unverified_guest_can_enter_a_person(event: Event, buyer: RevelUser) -> None:
    buyer.email_verified, buyer.guest = False, True

    rules.check_persons(buyer, event, _people("a@example.org"))


def test_no_lookup_of_an_account_or_a_ban(event: Event, buyer: RevelUser) -> None:
    with CaptureQueriesContext(connection) as queries:
        rules.check_persons(buyer, event, _people("a@example.org"))

    sql = " ".join(q["sql"] for q in queries.captured_queries).lower()
    assert "accounts_reveluser" not in sql and "ban" not in sql.replace("urban", "") and "blacklist" not in sql
