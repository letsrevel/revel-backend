"""Remove the kept tickets and series passes of erased accounts when their time is over (#2100).

An erased account keeps its issued tickets and passes (see ``events.service.account_deletion_service.kept_holdings``).
Each of them goes on its own, in any status:

- A ticket goes when its event ended more than ``HOLDINGS_RETENTION`` ago.
- A pass goes when its last covered event ended more than ``HOLDINGS_RETENTION`` ago and its series has no upcoming
  event. A cancelled pass can cover nothing more, so it does not wait for the upcoming events of the series, and an
  event that the series pass covers later does not count for it (only a pass without any date of its own uses it).

The last covered event comes from ``events.service.held_pass_dates``: the links of the pass, its tickets, and the stored
date of those that were removed before. A pass that never covered an event stays.

The account row goes, through the normal account deletion, when no ticket and no pass is left.
"""

import dataclasses
import typing as t
from collections import Counter
from datetime import datetime
from uuid import UUID

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Greatest

from accounts.models import RevelUser
from accounts.service.account_erasure import delete_related_files_after_commit
from accounts.tasks.gdpr import delete_user_account
from common.exception_logging import error_summary, traceback_without_text
from events.models import (
    AttendeeInvoice,
    CheckboxAcceptance,
    Dispute,
    Event,
    HeldSeriesPass,
    Payment,
    Refund,
    SeriesPass,
    Ticket,
)
from events.service.account_deletion_service import HOLDINGS_RETENTION, KeptHoldings, lock_holdings_of_account
from events.service.held_pass_dates import store_ends_of_removed_tickets, with_last_end
from events.service.platform_fee_record_service import record_removed_sales

logger = structlog.get_logger(__name__)


@dataclasses.dataclass
class CleanupResult:
    """What one run removed."""

    accounts: int = 0
    tickets: int = 0
    passes: int = 0
    rows_queued: int = 0  # accounts with nothing left, queued for the normal deletion
    rows_queued_again: int = 0  # the part of rows_queued that had nothing left before this run
    failed: int = 0


@dataclasses.dataclass(frozen=True)
class DueReport:
    """What a run would remove now: counts only."""

    accounts: int
    tickets_by_status: dict[str, int]
    passes: int
    payments: int
    unsettled_refunds: int
    open_disputes: int
    draft_invoices: int
    account_rows: int
    passes_without_event: int


def _due_tickets(now: datetime) -> QuerySet[Ticket]:
    return Ticket.objects.filter(user__erased_at__isnull=False, event__end__lt=now - HOLDINGS_RETENTION)


def _kept_passes() -> QuerySet[HeldSeriesPass]:
    """The passes of erased accounts, each with ``last_end``."""
    return with_last_end(HeldSeriesPass.objects.filter(user__erased_at__isnull=False))


def _due_passes(now: datetime) -> QuerySet[HeldSeriesPass]:
    """The passes to remove. All their tickets are due too, because ``last_end`` counts every ticket."""
    upcoming = Event.objects.filter(
        event_series=OuterRef("series_pass__event_series_id"), is_template=False, end__gte=now
    ).exclude(status=Event.EventStatus.CANCELLED)
    return _kept_passes().filter(  # type: ignore[misc]  # last_end is annotated
        Q(status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED) | ~Exists(upcoming),
        last_end__lt=now - HOLDINGS_RETENTION,
    )


def _accounts_with_work(now: datetime) -> QuerySet[RevelUser]:
    """The erased accounts with a due ticket or pass, and those with nothing left whose row still exists."""
    own = {"user": OuterRef("pk")}
    return RevelUser.objects.filter(
        Exists(_due_tickets(now).filter(**own))
        | Exists(_due_passes(now).filter(**own))
        | (~Exists(Ticket.objects.filter(**own)) & ~Exists(HeldSeriesPass.objects.filter(**own))),
        erased_at__isnull=False,
    )


def has_holdings(user: RevelUser) -> bool:
    """Whether ``user`` has any ticket or series pass, in any status."""
    return Ticket.objects.filter(user=user).exists() or HeldSeriesPass.objects.filter(user=user).exists()


def count_passes_without_event() -> int:
    """The kept passes that never covered an event. No rule ends them, so they stay."""
    return _kept_passes().filter(last_end__isnull=True).count()  # type: ignore[misc]


@transaction.atomic
def _remove_due_holdings(user_id: UUID, now: datetime) -> tuple[int, int, bool]:
    """Remove the due tickets and passes of one erased account, with their payments, answers and files.

    The locks, the sale records and the file delete are those of the account deletion.

    Returns:
        The number of tickets and of passes removed, and whether the account has nothing left.
    """
    user = RevelUser.objects.select_for_update(no_key=True).filter(pk=user_id, erased_at__isnull=False).first()
    if user is None:  # deleted meanwhile
        return 0, 0, False
    # Only the locks. release_capacity_of_account would give back the place of a PENDING ticket, and staff can set a
    # kept offline ticket back to PENDING. The sold count of a tier stays (#1639).
    _tickets, locked_passes = lock_holdings_of_account(user)
    # ponytail: the event rows are not locked, so an event that moves to a later date at this moment can still lose
    # a due ticket. Lock the events (they come before the tickets) if old events are ever moved in practice.
    due_tickets = frozenset(_due_tickets(now).filter(user=user).values_list("pk", flat=True))
    due_passes = frozenset(_due_passes(now).filter(user=user).values_list("pk", flat=True))
    # Read after the locks: a pass extension that held them can have added a ticket.
    kept = KeptHoldings(
        ticket_ids=frozenset(Ticket.objects.filter(user=user).values_list("pk", flat=True)) - due_tickets,
        pass_ids=frozenset(HeldSeriesPass.objects.filter(user=user).values_list("pk", flat=True)) - due_passes,
    )
    if due_tickets or due_passes:
        record_removed_sales(user, kept)
        delete_related_files_after_commit(user, kept)
        # A pass can sell again when its series gets new events, so each ACTIVE pass gives its place back. A cancelled
        # pass did that when it was cancelled.
        removed_active = Counter(
            held.series_pass_id
            for held in locked_passes
            if held.pk in due_passes and held.status == HeldSeriesPass.HeldSeriesPassStatus.ACTIVE
        )
        for series_pass_id, count in sorted(removed_active.items()):
            SeriesPass.objects.filter(pk=series_pass_id).update(
                quantity_sold=Greatest(F("quantity_sold") - count, Value(0))
            )
        store_ends_of_removed_tickets(Ticket.objects.filter(pk__in=due_tickets))
        # Payments and refunds cascade with the ticket. Ticket.held_pass is RESTRICT: the tickets go first.
        Ticket.objects.filter(pk__in=due_tickets).delete()
        HeldSeriesPass.objects.filter(pk__in=due_passes).delete()
        CheckboxAcceptance.objects.filter(user=user, tickets__isnull=True, held_pass__isnull=True).delete()
    return len(due_tickets), len(due_passes), not kept


def remove_due_kept_holdings(now: datetime, *, limit: int | None = None, user_id: UUID | None = None) -> CleanupResult:
    """Remove every due ticket and pass, one transaction for each account.

    A run that stops leaves each account done or untouched, and the next run continues. An account that fails is
    logged with its id and does not stop the others.

    Args:
        now: The time that the limits are compared with.
        limit: The most accounts to handle; None for all.
        user_id: Only this account; None for all.
    """
    accounts = _accounts_with_work(now).order_by("erased_at", "pk")
    if user_id is not None:
        accounts = accounts.filter(pk=user_id)
    result = CleanupResult()
    for account_id in list(accounts.values_list("pk", flat=True)[:limit]):
        try:
            tickets, passes, nothing_left = _remove_due_holdings(account_id, now)
            result.tickets += tickets
            result.passes += passes
            result.accounts += 1
            if nothing_left:
                # A lost run is found again: an erased account without holdings is selected on each run.
                delete_user_account.delay(str(account_id))
                result.rows_queued += 1
                if not tickets and not passes:
                    # Normal once: after a lost run, or when staff deleted the last ticket. The same id on each day
                    # means that its deletion always fails.
                    result.rows_queued_again += 1
                    logger.warning("kept_holdings_cleanup_row_queued_again", user_id=str(account_id))
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            result.failed += 1
            logger.error(
                "kept_holdings_cleanup_account_failed",
                user_id=str(account_id),
                error=error_summary(e),
                exception=traceback_without_text(e),
            )
    logger.info(
        "kept_holdings_cleanup_done",
        **dataclasses.asdict(result),
        passes_without_event=count_passes_without_event(),
    )
    return result


def report_due_holdings(now: datetime, *, user_id: UUID | None = None) -> DueReport:
    """Count what :func:`remove_due_kept_holdings` would remove now. It changes nothing."""
    own: dict[str, t.Any] = {} if user_id is None else {"user_id": user_id}
    accounts = _accounts_with_work(now) if user_id is None else _accounts_with_work(now).filter(pk=user_id)
    tickets = _due_tickets(now).filter(**own).order_by()
    passes = _due_passes(now).filter(**own)
    payments = Payment.objects.filter(ticket__in=tickets.values("pk")).order_by()
    stays = {"user": OuterRef("pk")}
    return DueReport(
        accounts=accounts.count(),
        tickets_by_status=dict(tickets.values_list("status").annotate(n=Count("pk"))),
        passes=passes.count(),
        payments=payments.count(),
        unsettled_refunds=Refund.objects.filter(
            payment__in=payments.values("pk"), status=Refund.RefundStatus.PENDING
        ).count(),
        open_disputes=Dispute.objects.exclude(status__in=Dispute.CLOSED_STATUSES)
        .filter(
            stripe_payment_intent_id__in=payments.exclude(stripe_payment_intent_id="").values(
                "stripe_payment_intent_id"
            )
        )
        .count(),
        draft_invoices=AttendeeInvoice.objects.filter(
            status=AttendeeInvoice.InvoiceStatus.DRAFT, stripe_session_id__in=payments.values("stripe_session_id")
        ).count(),
        account_rows=accounts.exclude(
            Exists(Ticket.objects.filter(**stays).exclude(pk__in=tickets.values("pk")))
            | Exists(HeldSeriesPass.objects.filter(**stays).exclude(pk__in=passes.values("pk")))
        ).count(),
        passes_without_event=_kept_passes().filter(last_end__isnull=True, **own).count(),  # type: ignore[misc]
    )
