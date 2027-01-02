"""The clean-up removes the kept tickets and passes of erased accounts when their time is over (#2100).

Each account is erased through ``delete_user_account`` while its events are upcoming or recent. The test then
moves the event dates into the past.
"""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import structlog
from celery.exceptions import SoftTimeLimitExceeded
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks import delete_user_account
from conftest import RevelUserFactory
from events.models import (
    CheckboxAcceptance,
    DiscountCode,
    Event,
    EventRSVP,
    HeldSeriesPass,
    Payment,
    PlatformFeeRecord,
    Refund,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
)
from events.service import kept_holdings_cleanup as cleanup
from events.service.account_deletion_service import lock_holdings_of_account
from events.service.event_update_service import delete_event
from events.service.platform_fee_record_service import record_removed_sales
from events.tasks import kept_holdings as kept_holdings_tasks
from events.tests.test_account_erasure.conftest import HOLDER_EMAIL, make_payment, make_ticket

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]

UPCOMING = -timedelta(days=7)
ACTIVE = HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
CANCELLED = HeldSeriesPass.HeldSeriesPassStatus.CANCELLED


def _erase(user: RevelUser) -> None:
    delete_user_account(str(user.pk))
    assert RevelUser.objects.get(pk=user.pk).erased_at is not None


def _age(event: Event, ago: timedelta) -> None:
    """Move ``event`` so that it ended ``ago`` before now."""
    end = timezone.now() - ago
    Event.objects.filter(pk=event.pk).update(start=end - timedelta(hours=2), end=end)


def _run(**kwargs: t.Any) -> cleanup.CleanupResult:
    return cleanup.remove_due_kept_holdings(timezone.now(), **kwargs)


def _exists(row: Ticket | HeldSeriesPass | Payment | Refund | RevelUser | CheckboxAcceptance) -> bool:
    return type(row)._default_manager.filter(pk=row.pk).exists()


def _pass(user: RevelUser, event: Event, *, link: bool = True, status: str = ACTIVE) -> HeldSeriesPass:
    """A held pass of the series of ``event``. With ``link``, the pass covers ``event`` through a tier link."""
    assert event.event_series is not None
    series_pass = SeriesPass.objects.create(
        event_series=event.event_series,
        name=f"Pass {SeriesPass.objects.count()}",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    if link:
        # A pass can cover public events only.
        Event.objects.filter(pk=event.pk).update(event_type=Event.EventType.PUBLIC)
        event.refresh_from_db()
        tier = TicketTier.objects.create(
            event=event,
            name=f"Pass tier {TicketTier.objects.count()}",
            price=0,
            currency="EUR",
            payment_method=TicketTier.PaymentMethod.FREE,
        )
        SeriesPassTierLink.objects.create(series_pass=series_pass, event=event, tier=tier)
    return HeldSeriesPass.objects.create(series_pass=series_pass, user=user, status=status, price_paid=0)


def _link(held: HeldSeriesPass, event: Event) -> None:
    """Make the series pass of ``held`` cover ``event`` too."""
    Event.objects.filter(pk=event.pk).update(event_type=Event.EventType.PUBLIC)
    event.refresh_from_db()
    tier = TicketTier.objects.create(event=event, name="Linked", price=0, payment_method="free")
    SeriesPassTierLink.objects.create(series_pass=held.series_pass, event=event, tier=tier)


def _answers(user: RevelUser, **kwargs: t.Any) -> CheckboxAcceptance:
    return CheckboxAcceptance.objects.create(
        user=user,
        answers=[{"text": "I am over 18", "required": True, "accepted": True}],
        answered_at=timezone.now(),
        **kwargs,
    )


@pytest.fixture
def other(revel_user_factory: RevelUserFactory) -> RevelUser:
    """A second account."""
    return revel_user_factory.create_user(email_verified=True)


# ---- the limit of a ticket


@pytest.mark.parametrize("cancelled", [False, True], ids=["active", "cancelled-with-open-refund"])
@pytest.mark.parametrize(("days", "due"), [(119, False), (121, True)])
def test_a_ticket_goes_with_its_payment_refund_and_row_only_after_the_limit(
    holder: RevelUser, ended_event_factory: Factory, days: int, due: bool, cancelled: bool
) -> None:
    """The limit is 120 days after the event end, also for a ticket that was cancelled after the erasure."""
    event = ended_event_factory(UPCOMING)
    ticket = make_ticket(holder, event)
    payment = make_payment(ticket)
    refund = Refund.objects.create(
        payment=payment,
        amount=Decimal("1.00"),
        currency="EUR",
        source=Refund.Source.ORGANIZER_API,
        status=Refund.RefundStatus.PENDING,
    )
    _erase(holder)
    if cancelled:
        Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.TicketStatus.CANCELLED)
    _age(event, timedelta(days=days))

    result = _run()

    assert [_exists(row) for row in (ticket, payment, refund, holder)] == [not due] * 4
    assert (result.tickets, result.rows_queued, result.failed) == (int(due), int(due), 0)
    assert PlatformFeeRecord.objects.exists() is due  # the sale stays on a record


@pytest.mark.parametrize(
    ("first", "moved", "due"),
    [
        (timedelta(days=130), timedelta(days=10), False),
        (timedelta(days=10), timedelta(days=130), True),
    ],
    ids=["moved-later-stays", "moved-earlier-goes"],
)
def test_the_current_event_end_decides(
    holder: RevelUser, ended_event_factory: Factory, first: timedelta, moved: timedelta, due: bool
) -> None:
    """The run reads the event end at run time, not the end at the time of the erasure."""
    event = ended_event_factory(UPCOMING)
    ticket = make_ticket(holder, event)
    _erase(holder)
    _age(event, first)
    _age(event, moved)

    _run()

    assert _exists(ticket) is not due


def test_each_ticket_of_one_account_goes_on_its_own(holder: RevelUser, ended_event_factory: Factory) -> None:
    """The old ticket goes. The recent ticket keeps its holder data, its payment and the account row."""
    old_event, recent_event = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    old, recent = make_ticket(holder, old_event), make_ticket(holder, recent_event)
    old_payment, recent_payment = make_payment(old), make_payment(recent)
    _erase(holder)
    _age(old_event, timedelta(days=121))
    _age(recent_event, timedelta(days=10))

    result = _run()

    assert (_exists(old), _exists(old_payment)) == (False, False)
    assert (_exists(recent), _exists(recent_payment), _exists(holder)) == (True, True, True)
    assert Ticket.objects.get(pk=recent.pk).holder_email == HOLDER_EMAIL
    assert (result.tickets, result.rows_queued) == (1, 0)


def test_a_second_deletion_run_keeps_a_cancelled_ticket_that_is_not_due(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """The normal deletion of an erased account does not remove a kept ticket before its time."""
    ticket = make_ticket(holder, ended_event_factory(UPCOMING))
    _erase(holder)
    Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.TicketStatus.CANCELLED)

    delete_user_account(str(holder.pk))

    assert (_exists(ticket), _exists(holder)) == (True, True)
    assert Ticket.objects.get(pk=ticket.pk).holder_email == HOLDER_EMAIL


# ---- series passes


def test_a_later_run_removes_a_pass_whose_tickets_are_already_gone(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """An upcoming event of the series holds the pass. The tier link still dates the pass after its tickets go."""
    covered, upcoming = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    ticket = make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _age(covered, timedelta(days=121))

    first = _run()

    assert (_exists(ticket), _exists(held), _exists(holder)) == (False, True, True)
    assert (first.tickets, first.passes) == (1, 0)

    _age(upcoming, timedelta(days=200))
    second = _run()

    assert (_exists(held), _exists(holder)) == (False, False)
    assert (second.tickets, second.passes, second.rows_queued) == (0, 1, 1)


@pytest.mark.parametrize(
    ("changes", "holds"),
    [
        ({}, True),
        ({"status": Event.EventStatus.DRAFT}, True),
        ({"status": Event.EventStatus.CANCELLED}, False),
        ({"is_template": True, "status": Event.EventStatus.DRAFT}, False),
    ],
    ids=["open", "draft", "cancelled", "template"],
)
def test_which_upcoming_events_hold_an_active_pass(
    holder: RevelUser, ended_event_factory: Factory, changes: dict[str, t.Any], holds: bool
) -> None:
    """An upcoming event holds the pass when it is not cancelled and not the template."""
    covered, upcoming = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    _erase(holder)
    Event.objects.filter(pk=upcoming.pk).update(**changes)
    _age(covered, timedelta(days=121))

    _run()

    assert _exists(held) is holds


@pytest.mark.parametrize(("days", "due"), [(119, False), (121, True)])
def test_a_cancelled_pass_does_not_wait_for_the_series(
    holder: RevelUser, ended_event_factory: Factory, days: int, due: bool
) -> None:
    """A cancelled pass goes 120 days after its last covered event, also when the series continues."""
    covered = ended_event_factory(UPCOMING)
    ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(status=CANCELLED)
    _age(covered, timedelta(days=days))

    _run()

    assert _exists(held) is not due


@pytest.mark.parametrize(
    ("link_days", "ticket_days", "due"),
    [(None, 121, True), (121, None, True), (121, 10, False), (10, 121, False)],
    ids=["ticket-only", "link-only", "later-ticket", "later-link"],
)
def test_the_last_covered_event_comes_from_links_and_tickets(
    holder: RevelUser,
    ended_event_factory: Factory,
    link_days: int | None,
    ticket_days: int | None,
    due: bool,
) -> None:
    """The latest end of all linked events and ticket events dates the pass."""
    linked, attended = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    held = _pass(holder, linked, link=link_days is not None)
    if ticket_days is not None:
        make_ticket(holder, attended, held_pass=held)
    _erase(holder)
    # An event without a role in this case is old too, so that it does not hold the pass as an upcoming event.
    _age(linked, timedelta(days=link_days or 300))
    _age(attended, timedelta(days=ticket_days or 300))

    _run()

    assert _exists(held) is not due


def test_a_pass_without_a_covered_event_stays_and_is_counted(holder: RevelUser, ended_event_factory: Factory) -> None:
    """No rule ends a pass that covers no event. The count reports it."""
    event = ended_event_factory(UPCOMING)
    held = _pass(holder, event, link=False)
    _erase(holder)
    _age(event, timedelta(days=400))

    result = _run()

    assert (_exists(held), _exists(holder)) == (True, True)
    assert (result.accounts, result.passes) == (0, 0)
    assert cleanup.count_passes_without_event() == 1


# ---- checkbox answers


def test_ticket_answers_stay_while_a_remaining_ticket_uses_them(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """The answers of two tickets go with the second ticket, not with the first."""
    first_event, second_event = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    shared = _answers(holder, event=first_event)
    own = _answers(holder, event=first_event)
    make_ticket(holder, first_event, checkbox_acceptance=shared)
    make_ticket(holder, first_event, checkbox_acceptance=own)
    make_ticket(holder, second_event, checkbox_acceptance=shared)
    _erase(holder)
    _age(first_event, timedelta(days=121))

    _run()

    assert (_exists(shared), _exists(own)) == (True, False)

    _age(second_event, timedelta(days=121))
    _run()

    assert not _exists(shared)


def test_pass_answers_stay_while_the_pass_stays(holder: RevelUser, ended_event_factory: Factory) -> None:
    """The remaining pass uses its answers after its tickets are gone."""
    covered, upcoming = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    answers = _answers(holder, held_pass=held)
    make_ticket(holder, covered, held_pass=held, checkbox_acceptance=answers)
    _erase(holder)
    _age(covered, timedelta(days=121))

    _run()

    assert (_exists(held), _exists(answers)) == (True, True)

    _age(upcoming, timedelta(days=200))
    _run()

    assert not _exists(answers)


# ---- places


@pytest.mark.parametrize("due", [False, True])
def test_an_unpaid_kept_ticket_keeps_its_place(holder: RevelUser, ended_event_factory: Factory, due: bool) -> None:
    """Staff can set a kept offline ticket back to PENDING. The run gives back no place and no discount use."""
    old, other_event = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    make_ticket(holder, old)
    code = DiscountCode.objects.create(
        organization=old.organization, code="KEPT", discount_type="percentage", discount_value=10, times_used=1
    )
    unpaid = make_ticket(holder, old if due else other_event, discount_code=code)
    TicketTier.objects.filter(pk=unpaid.tier_id).update(quantity_sold=1)
    _erase(holder)
    Ticket.objects.filter(pk=unpaid.pk).update(status=Ticket.TicketStatus.PENDING)
    _age(old, timedelta(days=121))

    _run()

    code.refresh_from_db()
    assert _exists(unpaid) is not due
    assert (TicketTier.objects.get(pk=unpaid.tier_id).quantity_sold, code.times_used) == (1, 1)


@pytest.mark.parametrize("status", [ACTIVE, CANCELLED])
def test_a_second_deletion_run_keeps_a_pass_without_a_ticket(
    holder: RevelUser, ended_event_factory: Factory, status: str
) -> None:
    """The pass alone keeps the account row, in any status, with the name and email that were kept."""
    held = _pass(holder, ended_event_factory(UPCOMING))
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(status=status)

    delete_user_account(str(holder.pk))

    held.refresh_from_db()
    assert _exists(holder)
    assert held.holder_email == HOLDER_EMAIL


def test_a_cancelled_linked_event_does_not_hold_the_pass(holder: RevelUser, ended_event_factory: Factory) -> None:
    """A cancelled event is not covered, so its later date does not extend the time of the pass."""
    covered, cancelled = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=300))
    held = _pass(holder, covered)
    _link(held, cancelled)
    _erase(holder)
    Event.objects.filter(pk=cancelled.pk).update(status=Event.EventStatus.CANCELLED)
    _age(covered, timedelta(days=121))

    _run()

    assert not _exists(held)


def test_a_pass_goes_on_time_when_its_event_is_deleted_after_the_tickets(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """Without its ticket, the past event can be deleted with its link. The pass keeps the date of its last event."""
    covered, upcoming = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _age(covered, timedelta(days=121))
    _run()
    covered.refresh_from_db()

    delete_event(covered)

    assert not held.series_pass.tier_links.exists()
    assert cleanup.count_passes_without_event() == 0
    _run()
    assert _exists(held)  # the series still has an upcoming event

    _age(upcoming, timedelta(days=1))
    _run()

    assert not _exists(held)
    assert not _exists(holder)


@pytest.mark.parametrize("stored_at", ["erasure", "run"])
def test_a_pass_goes_on_time_when_the_erasure_removed_its_old_ticket(
    holder: RevelUser, ended_event_factory: Factory, stored_at: str
) -> None:
    """The erasure stores the date. A run also stores it for an account that was erased before, with nothing due."""
    covered, upcoming = ended_event_factory(timedelta(days=130)), ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    ticket = make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    assert (_exists(ticket), _exists(held)) == (False, True)
    if stored_at == "run":
        HeldSeriesPass.objects.filter(pk=held.pk).update(last_covered_end=None)
        _run()
    delete_event(covered)
    _age(upcoming, timedelta(days=1))

    _run()

    assert not _exists(held)
    assert not _exists(holder)


def test_a_pass_goes_when_its_only_event_was_cancelled(holder: RevelUser, ended_event_factory: Factory) -> None:
    """The erasure removes the cancelled ticket. The end of the cancelled event still ends the time of the pass."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    make_ticket(holder, covered, status=Ticket.TicketStatus.CANCELLED, held_pass=held)
    Event.objects.filter(pk=covered.pk).update(status=Event.EventStatus.CANCELLED)
    _erase(holder)
    _age(covered, timedelta(days=119))
    _run()
    assert _exists(held)
    _age(covered, timedelta(days=121))

    _run()

    assert not _exists(held)


def test_the_end_of_an_event_that_never_took_place_is_not_stored(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """A future event that is deleted later does not extend the time of the pass."""
    covered, future = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=300))
    held = _pass(holder, covered)
    _link(held, future)
    make_ticket(holder, covered, held_pass=held)
    _erase(holder)
    _age(covered, timedelta(days=121))
    _run()
    for event in (covered, future):
        event.refresh_from_db()
        delete_event(event)

    _run()

    assert not _exists(held)


def test_a_covered_event_that_moves_to_the_future_wins_over_the_stored_date(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """The current end of a live event decides. A cancelled pass shows it: no upcoming event holds it."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(
        status=CANCELLED, last_covered_end=timezone.now() - timedelta(days=130)
    )

    _run()
    assert _exists(held)

    _age(covered, timedelta(days=121))
    _run()

    assert not _exists(held)


def test_a_ticket_for_a_cancelled_event_holds_its_pass(holder: RevelUser, ended_event_factory: Factory) -> None:
    """The ticket is not due yet, so the pass is not due either."""
    covered, cancelled = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    held = _pass(holder, covered)
    ticket = make_ticket(holder, cancelled, held_pass=held)
    _erase(holder)
    Event.objects.filter(pk=cancelled.pk).update(status=Event.EventStatus.CANCELLED)
    _age(covered, timedelta(days=200))
    _age(cancelled, timedelta(days=100))

    result = _run()

    assert (_exists(ticket), _exists(held), result.failed) == (True, True, 0)


def test_a_pass_that_stays_keeps_its_place(holder: RevelUser, ended_event_factory: Factory) -> None:
    """A run that removes a ticket of the account gives no place of the remaining pass back."""
    covered, _upcoming = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    held = _pass(holder, covered)
    ticket = make_ticket(holder, covered, held_pass=held)
    SeriesPass.objects.filter(pk=held.series_pass_id).update(quantity_sold=1)
    _erase(holder)
    _age(covered, timedelta(days=121))

    _run()

    assert (_exists(ticket), _exists(held)) == (False, True)
    assert SeriesPass.objects.get(pk=held.series_pass_id).quantity_sold == 1


def test_a_ticket_that_arrives_while_the_run_waits_for_the_locks_stays_whole(
    holder: RevelUser, ended_event_factory: Factory
) -> None:
    """A pass extension can add a ticket before the run gets its locks. The sale and the ticket stay live."""
    old, later = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=30))
    make_ticket(holder, old)
    _erase(holder)
    _age(old, timedelta(days=121))
    real = lock_holdings_of_account
    added: list[Payment] = []

    def _add_then_lock(user: RevelUser) -> t.Any:
        locked = real(user)
        added.append(make_payment(make_ticket(user, later)))
        return locked

    with patch.object(cleanup, "lock_holdings_of_account", _add_then_lock):
        result = _run()

    assert (result.tickets, result.failed) == (1, 0)
    assert _exists(added[0].ticket)
    assert not PlatformFeeRecord.objects.filter(pk=added[0].pk).exists()


@pytest.mark.parametrize(("status", "sold_after"), [(ACTIVE, 1), (CANCELLED, 2)])
def test_a_removed_active_pass_gives_its_place_back_once(
    holder: RevelUser, other: RevelUser, ended_event_factory: Factory, status: str, sold_after: int
) -> None:
    """A cancelled pass gave its place back before. The pass of another holder keeps its place."""
    covered = ended_event_factory(UPCOMING)
    held = _pass(holder, covered)
    remaining = HeldSeriesPass.objects.create(series_pass=held.series_pass, user=other, status=ACTIVE, price_paid=0)
    SeriesPass.objects.filter(pk=held.series_pass_id).update(total_quantity=2, quantity_sold=2)
    _erase(holder)
    HeldSeriesPass.objects.filter(pk=held.pk).update(status=status)
    _age(covered, timedelta(days=119))
    _run()
    assert SeriesPass.objects.get(pk=held.series_pass_id).quantity_sold == 2
    _age(covered, timedelta(days=121))

    _run()
    _run()

    assert (_exists(held), _exists(remaining)) == (False, True)
    assert SeriesPass.objects.get(pk=held.series_pass_id).quantity_sold == sold_after


# ---- scope


def test_a_live_account_is_not_touched(holder: RevelUser, other: RevelUser, ended_event_factory: Factory) -> None:
    """Only erased accounts have a limit."""
    event = ended_event_factory(UPCOMING)
    erased_ticket = make_ticket(holder, event)
    live_ticket = make_ticket(other, event)
    live_pass = _pass(other, event)
    live_payment = make_payment(live_ticket)
    rsvp = EventRSVP.objects.create(event=event, user=other, status=EventRSVP.RsvpStatus.YES)
    live_answers = _answers(other, event=event, rsvp=rsvp)
    _erase(holder)
    _age(event, timedelta(days=121))

    _run()

    assert not _exists(erased_ticket)
    assert [_exists(row) for row in (live_ticket, live_pass, live_payment, live_answers, other)] == [True] * 5


def test_user_id_limits_the_run_to_one_account(
    holder: RevelUser, other: RevelUser, ended_event_factory: Factory
) -> None:
    """The rows of another erased account stay, also when they are due."""
    event = ended_event_factory(UPCOMING)
    mine, theirs = make_ticket(holder, event), make_ticket(other, event)
    _erase(holder)
    _erase(other)
    _age(event, timedelta(days=121))

    result = _run(user_id=holder.pk)

    assert (_exists(mine), _exists(holder)) == (False, False)
    assert (_exists(theirs), _exists(other)) == (True, True)
    assert result.accounts == 1


# ---- capacity


def test_the_tier_sold_count_stays_and_the_attendee_count_goes_down(
    holder: RevelUser, ended_event_factory: Factory, django_capture_on_commit_callbacks: t.Any
) -> None:
    """The sold count says how many places were sold. The attendee count follows the ticket rows."""
    event = ended_event_factory(UPCOMING)
    with django_capture_on_commit_callbacks(execute=True):
        ticket = make_ticket(holder, event)
    TicketTier.objects.filter(pk=ticket.tier_id).update(quantity_sold=1)
    _erase(holder)
    _age(event, timedelta(days=121))
    assert Event.objects.get(pk=event.pk).attendee_count == 1

    with django_capture_on_commit_callbacks(execute=True):
        _run()

    assert not _exists(ticket)
    assert TicketTier.objects.get(pk=ticket.tier_id).quantity_sold == 1
    assert Event.objects.get(pk=event.pk).attendee_count == 0


# ---- robustness


def _two_due_accounts(
    first: RevelUser, second: RevelUser, ended_event_factory: Factory
) -> tuple[Ticket, Ticket, Payment, Payment]:
    """Two erased accounts with a due ticket each. The run takes ``first`` before ``second``."""
    event = ended_event_factory(UPCOMING)
    tickets = make_ticket(first, event), make_ticket(second, event)
    payments = make_payment(tickets[0]), make_payment(tickets[1])
    _erase(first)
    _erase(second)
    _age(event, timedelta(days=121))
    return (*tickets, *payments)


def _fail_for(account: RevelUser, error: BaseException) -> t.Callable[..., int]:
    """``record_removed_sales`` that writes the records and then raises for ``account``."""

    def _record(user: RevelUser, kept: t.Any) -> int:
        count = record_removed_sales(user, kept)
        if user.pk == account.pk:
            raise error
        return count

    return _record


def test_a_second_run_changes_nothing(holder: RevelUser, ended_event_factory: Factory) -> None:
    """A repeat does not select the account again."""
    old_event, recent_event = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    make_ticket(holder, old_event)
    recent = make_ticket(holder, recent_event)
    _erase(holder)
    _age(old_event, timedelta(days=121))
    _run()
    records = PlatformFeeRecord.objects.count()

    result = _run()

    assert result == cleanup.CleanupResult()
    assert list(Ticket.objects.values_list("pk", flat=True)) == [recent.pk]
    assert PlatformFeeRecord.objects.count() == records


def test_a_failed_account_is_untouched_and_the_others_are_done(
    holder: RevelUser, other: RevelUser, ended_event_factory: Factory
) -> None:
    """One transaction for each account. The log holds no email and no name."""
    failing_ticket, done_ticket, failing_payment, _ = _two_due_accounts(holder, other, ended_event_factory)
    error = RuntimeError(f"bad row of {HOLDER_EMAIL}, Ada Lovelace (Ada L)")

    with (
        patch.object(cleanup, "record_removed_sales", _fail_for(holder, error)),
        structlog.testing.capture_logs() as logs,
    ):
        result = _run()

    assert (result.failed, result.accounts, result.tickets) == (1, 1, 1)
    assert [_exists(row) for row in (failing_ticket, failing_payment, holder)] == [True] * 3
    assert (_exists(done_ticket), _exists(other)) == (False, False)
    assert PlatformFeeRecord.objects.count() == 1  # the record of the failed account is rolled back
    [failure] = [entry for entry in logs if entry["event"] == "kept_holdings_cleanup_account_failed"]
    assert failure["user_id"] == str(holder.pk)
    assert not any(secret in str(logs) for secret in (HOLDER_EMAIL, "Ada", "Lovelace"))


def test_the_task_fails_when_an_account_failed(
    holder: RevelUser, other: RevelUser, ended_event_factory: Factory
) -> None:
    """The task does the other accounts and then ends as failed."""
    failing_ticket, done_ticket, *_ = _two_due_accounts(holder, other, ended_event_factory)

    with (
        patch.object(cleanup, "record_removed_sales", _fail_for(holder, ValueError("x"))),
        pytest.raises(RuntimeError, match="1 accounts failed"),
    ):
        kept_holdings_tasks.remove_due_kept_holdings()

    assert (_exists(failing_ticket), _exists(done_ticket)) == (True, False)


def test_a_stopped_run_is_finished_by_the_next_run(
    holder: RevelUser, other: RevelUser, ended_event_factory: Factory
) -> None:
    """A time limit stops the run. It is not a failed account, and the open account stays whole."""
    done_ticket, open_ticket, _, open_payment = _two_due_accounts(holder, other, ended_event_factory)

    with (
        patch.object(cleanup, "record_removed_sales", _fail_for(other, SoftTimeLimitExceeded())),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        _run()

    assert (_exists(done_ticket), _exists(holder)) == (False, False)
    assert [_exists(row) for row in (open_ticket, open_payment, other)] == [True] * 3
    assert PlatformFeeRecord.objects.count() == 1

    _run()

    assert (_exists(open_ticket), _exists(other)) == (False, False)


def test_a_lost_row_delete_is_found_by_the_next_run(holder: RevelUser, ended_event_factory: Factory) -> None:
    """An erased account without holdings is selected again."""
    event = ended_event_factory(UPCOMING)
    ticket = make_ticket(holder, event)
    _erase(holder)
    _age(event, timedelta(days=121))

    with patch.object(delete_user_account, "delay", side_effect=ConnectionError("broker down")):
        first = _run()

    assert (_exists(ticket), _exists(holder)) == (False, True)
    assert (first.failed, first.rows_queued) == (1, 0)

    second = _run()

    assert not _exists(holder)
    assert (second.failed, second.rows_queued) == (0, 1)


# ---- files


def _with_files(row: Ticket | HeldSeriesPass) -> list[str]:
    row.pdf_file.save("a.pdf", ContentFile(b"%PDF-1.4"), save=False)
    row.pkpass_file.save("a.pkpass", ContentFile(b"pkpass"), save=False)
    type(row)._default_manager.filter(pk=row.pk).update(pdf_file=row.pdf_file.name, pkpass_file=row.pkpass_file.name)
    return [str(row.pdf_file.name), str(row.pkpass_file.name)]


def _stored(names: list[str]) -> list[bool]:
    return [default_storage.exists(name) for name in names]


def test_the_files_of_removed_rows_go_after_the_commit(
    holder: RevelUser,
    ended_event_factory: Factory,
    media_root: t.Any,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """The files of a removed ticket go after the commit. The remaining ticket and pass keep their files."""
    old_event, recent_event = ended_event_factory(UPCOMING), ended_event_factory(-timedelta(days=8))
    old_ticket, recent_ticket = make_ticket(holder, old_event), make_ticket(holder, recent_event)
    held = _pass(holder, old_event)
    gone = _with_files(old_ticket)
    kept = _with_files(recent_ticket) + _with_files(held)
    _erase(holder)
    _age(old_event, timedelta(days=121))

    with django_capture_on_commit_callbacks(execute=True):
        _run()

    assert (_exists(old_ticket), _exists(held)) == (False, True)  # the recent event holds the series
    assert _stored(gone) == [False, False]
    assert _stored(kept) == [True] * 4


def test_the_files_of_a_removed_pass_go(
    holder: RevelUser,
    ended_event_factory: Factory,
    media_root: t.Any,
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    """A removed pass loses its files, and only after the commit."""
    event = ended_event_factory(UPCOMING)
    held = _pass(holder, event)
    names = _with_files(held)
    _erase(holder)
    _age(event, timedelta(days=121))

    with django_capture_on_commit_callbacks() as callbacks:
        _run()

    assert not _exists(held)
    assert _stored(names) == [True, True]  # not before the commit
    for callback in callbacks:
        callback()
    assert _stored(names) == [False, False]
