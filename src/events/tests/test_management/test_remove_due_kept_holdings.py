"""The ``remove_due_kept_holdings`` command and the daily task row (#2100)."""

import ast
import typing as t
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from celery import current_app
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from conftest import RevelUserFactory
from events.models import (
    AttendeeInvoice,
    Dispute,
    Event,
    EventSeries,
    HeldSeriesPass,
    Organization,
    Payment,
    PlatformFeeRecord,
    Refund,
    SeriesPass,
    SeriesPassTierLink,
    Ticket,
    TicketTier,
)
from events.service import kept_holdings_cleanup

pytestmark = pytest.mark.django_db

_NAMES = ("ada@example.com", "bob@example.com", "Ada", "Lovelace", "Bob", "Babbage")


@pytest.fixture(autouse=True)
def outside_services(settings: t.Any, tmp_path: t.Any) -> None:
    """Keep the files of the test in its own folder."""
    settings.MEDIA_ROOT = str(tmp_path)


def _event(organization: Organization, series: EventSeries, name: str) -> Event:
    end = timezone.now() + timedelta(days=5)
    return Event.objects.create(
        organization=organization,
        event_series=series,
        name=name,
        start=end - timedelta(hours=2),
        end=end,
        status="open",
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        requires_ticket=True,
    )


def _ticket(user: RevelUser, event: Event) -> Ticket:
    tier = TicketTier.objects.create(
        event=event,
        name=f"Tier {TicketTier.objects.count()}",
        price=10,
        payment_method=TicketTier.PaymentMethod.ONLINE,
    )
    return Ticket.objects.create(event=event, tier=tier, user=user)


def _payment(ticket: Ticket) -> Payment:
    return Payment.objects.create(
        ticket=ticket,
        user=ticket.user,
        amount=Decimal("10.00"),
        platform_fee=Decimal("0.50"),
        currency="EUR",
        status=Payment.PaymentStatus.SUCCEEDED,
        stripe_session_id=f"cs_{ticket.pk}",
        stripe_payment_intent_id=f"pi_{ticket.pk}",
    )


def _pending_refund(payment: Payment) -> None:
    Refund.objects.create(
        payment=payment,
        amount=Decimal("1.00"),
        currency="EUR",
        status=Refund.RefundStatus.PENDING,
        source=Refund.Source.ORGANIZER_API,
    )


def _dispute(payment: Payment, status: str) -> None:
    Dispute.objects.create(
        stripe_dispute_id=f"dp_{status}",
        stripe_payment_intent_id=str(payment.stripe_payment_intent_id),
        amount=Decimal("10.00"),
        currency="EUR",
        status=status,
    )


def _held_pass(user: RevelUser, series: EventSeries) -> HeldSeriesPass:
    series_pass = SeriesPass.objects.create(
        event_series=series,
        name=f"Pass {series.slug}",
        price=Decimal("0"),
        pro_rata_discount=Decimal("0"),
        currency="EUR",
        payment_method=TicketTier.PaymentMethod.FREE,
    )
    return HeldSeriesPass.objects.create(series_pass=series_pass, user=user, status="active", price_paid=0)


class Accounts(t.NamedTuple):
    """``ada`` keeps one ticket and one pass after the run; ``bob`` has nothing left."""

    ada: RevelUser
    bob: RevelUser


@pytest.fixture
def accounts(revel_user_factory: RevelUserFactory, organization: Organization) -> Accounts:
    """Two erased accounts with due and not-due rows, and rows that no count may include."""
    ada = revel_user_factory.create_user(
        username="ada@example.com", email="ada@example.com", first_name="Ada", last_name="Lovelace"
    )
    bob = revel_user_factory.create_user(
        username="bob@example.com", email="bob@example.com", first_name="Bob", last_name="Babbage"
    )
    series, old_series, empty_series = [
        EventSeries.objects.create(organization=organization, name=slug, slug=slug)
        for slug in ("running", "old", "empty")
    ]
    old = _event(organization, series, "Old")
    upcoming = _event(organization, series, "Upcoming")
    covered = _event(organization, old_series, "Covered")

    due = _payment(_ticket(ada, old))
    cancelled = _ticket(ada, old)
    kept = _payment(_ticket(ada, upcoming))
    bobs = _payment(_ticket(bob, old))

    due_pass = _held_pass(ada, old_series)
    link_tier = TicketTier.objects.create(event=covered, name="Covered", price=10)
    SeriesPassTierLink.objects.create(series_pass=due_pass.series_pass, event=covered, tier=link_tier)
    _held_pass(ada, empty_series)  # it covers no event
    live = revel_user_factory.create_user(username="live@example.com", email="live@example.com")
    _payment(_ticket(live, old))
    for series_pass in SeriesPass.objects.all():
        HeldSeriesPass.objects.create(series_pass=series_pass, user=live, status="active", price_paid=0)

    for user in (ada, bob):
        delete_user_account(str(user.pk))
    assert RevelUser.objects.filter(pk__in=[ada.pk, bob.pk], erased_at__isnull=False).count() == 2

    Ticket.objects.filter(pk=cancelled.pk).update(status=Ticket.TicketStatus.CANCELLED)
    for payment in (due, kept):
        _pending_refund(payment)
    Refund.objects.create(
        payment=bobs,
        amount=Decimal("1.00"),
        currency="EUR",
        status=Refund.RefundStatus.SUCCEEDED,
        source=Refund.Source.ORGANIZER_API,
    )
    _dispute(due, Dispute.DisputeStatus.NEEDS_RESPONSE)
    _dispute(bobs, Dispute.DisputeStatus.WON)
    _dispute(kept, Dispute.DisputeStatus.UNDER_REVIEW)
    for number, payment in enumerate((due, kept, bobs)):
        AttendeeInvoice.objects.create(
            stripe_session_id=payment.stripe_session_id,
            invoice_number=f"D-{number}",
            status=AttendeeInvoice.InvoiceStatus.ISSUED if payment == bobs else AttendeeInvoice.InvoiceStatus.DRAFT,
            total_gross=10,
            total_net=10,
            total_vat=0,
            vat_rate=0,
            currency="EUR",
            seller_name="Seller",
            buyer_name="Buyer",
        )
    end = timezone.now() - timedelta(days=200)
    Event.objects.filter(pk__in=[old.pk, covered.pk]).update(start=end - timedelta(hours=2), end=end)
    return Accounts(ada, bob)


def _run(*args: str) -> str:
    out = StringIO()
    call_command("remove_due_kept_holdings", *args, stdout=out)
    return out.getvalue()


def _printed(output: str) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)


def _row_counts() -> dict[str, int]:
    models = (Ticket, Payment, HeldSeriesPass, RevelUser, PlatformFeeRecord)
    return {model.__name__: model._default_manager.count() for model in models}


_BOTH = {
    "accounts": "2",
    "passes": "1",
    "payments": "2",
    "unsettled_refunds": "1",
    "open_disputes": "1",
    "draft_invoices": "1",
    "account_rows": "1",
    "passes_without_event": "1",
}
_BOB = {
    "accounts": "1",
    "tickets_by_status": "{'active': 1}",
    "passes": "0",
    "payments": "1",
    "unsettled_refunds": "0",
    "open_disputes": "0",
    "draft_invoices": "0",
    "account_rows": "1",
    "passes_without_event": "0",
}


def test_without_apply_it_counts_and_writes_nothing(accounts: Accounts) -> None:
    before = _row_counts()
    tickets = list(Ticket.objects.order_by("pk").values())

    with patch.object(delete_user_account, "delay") as delay:
        output = _run()

    printed = _printed(output)
    assert ast.literal_eval(printed.pop("tickets_by_status")) == {"active": 2, "cancelled": 1}
    assert printed == _BOTH
    assert "Nothing was removed" in output
    assert _row_counts() == before
    assert list(Ticket.objects.order_by("pk").values()) == tickets
    delay.assert_not_called()
    for text in _NAMES:
        assert text not in output


def test_apply_removes_what_was_counted(accounts: Accounts) -> None:
    before = _row_counts()

    output = _run("--apply")

    after = _row_counts()
    assert before["Ticket"] - after["Ticket"] == 3
    assert before["Payment"] - after["Payment"] == 2
    assert before["HeldSeriesPass"] - after["HeldSeriesPass"] == 1
    assert before["RevelUser"] - after["RevelUser"] == 1
    assert not RevelUser.objects.filter(pk=accounts.bob.pk).exists()
    assert RevelUser.objects.filter(pk=accounts.ada.pk).exists()
    assert (
        "Removed: {'accounts': 2, 'tickets': 3, 'passes': 1, 'rows_queued': 1, 'rows_queued_again': 0, 'failed': 0}"
        in output
    )
    for text in _NAMES:
        assert text not in output


def test_user_limits_the_count_and_the_removal(accounts: Accounts) -> None:
    before = _row_counts()

    counted = _printed(_run("--user", str(accounts.bob.pk)))

    assert counted == _BOB
    assert _row_counts() == before

    _run("--user", str(accounts.bob.pk), "--apply")

    assert Ticket.objects.filter(user=accounts.ada).count() == 3
    assert HeldSeriesPass.objects.filter(user=accounts.ada).count() == 2
    assert not RevelUser.objects.filter(pk=accounts.bob.pk).exists()


def test_a_failed_account_gives_a_command_error_and_the_others_are_done(accounts: Accounts) -> None:
    real = kept_holdings_cleanup._remove_due_holdings

    def _fail_for_ada(user_id: t.Any, now: t.Any) -> tuple[int, int, bool]:
        if user_id == accounts.ada.pk:
            raise ValueError("boom")
        return real(user_id, now)

    with (
        patch.object(kept_holdings_cleanup, "_remove_due_holdings", _fail_for_ada),
        pytest.raises(CommandError, match="1 accounts failed"),
    ):
        _run("--apply")

    assert Ticket.objects.filter(user=accounts.ada).count() == 3
    assert not RevelUser.objects.filter(pk=accounts.bob.pk).exists()


def test_the_beat_row_is_daily_switched_off_and_names_a_registered_task() -> None:
    row = PeriodicTask.objects.select_related("crontab").get(task="events.remove_due_kept_holdings")

    assert not row.enabled
    assert row.crontab is not None
    assert (row.crontab.day_of_week, row.crontab.day_of_month, row.crontab.month_of_year) == ("*", "*", "*")
    assert (row.crontab.minute, row.crontab.hour, str(row.crontab.timezone)) == ("50", "3", "Europe/Vienna")
    assert row.task in current_app.tasks
