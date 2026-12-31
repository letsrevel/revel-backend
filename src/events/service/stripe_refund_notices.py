"""What the organizer and the buyer hear about a refund that failed or that matched no ticket.

The refund webhooks (``stripe_webhook_refunds``) call these functions inside their atomic block.
"""

import typing as t
import uuid
from dataclasses import dataclass
from decimal import Decimal

import structlog

from events.models import Organization, Payment, PlatformFeeRecord, Refund, Ticket
from events.models.attendee_invoice import AttendeeInvoiceCreditNote
from events.service import sale_record_refunds
from events.utils.currency import from_stripe_amount, to_stripe_amount
from events.utils.erased_holder import holder_email
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.signals.payment import send_refund_failed, send_refund_unmatched, send_ticket_refund_failed
from notifications.signals.ticket import staff_holder_name

logger = structlog.get_logger(__name__)


@dataclass
class FailedRefundRow:
    """A Refund row that this delivery moved to FAILED (input for the alerts)."""

    row: Refund
    payment: Payment
    refund: dict[str, t.Any]
    previous_row_status: str
    previous_payment_status: str


def distinct_amounts(payments: list[Payment]) -> set[tuple[int, str]]:
    """Return the distinct (smallest-unit gross amount, currency) pairs across payments.

    Used only for the unmatched-refund notification's ``reason`` field (informational).
    Matching itself compares remaining-refundable balances — see
    ``stripe_webhook_refunds._distinct_remaining_amounts``.
    """
    return {(to_stripe_amount(p.amount, p.currency), p.currency) for p in payments}


def report_removed_ticket_failure(
    refund: dict[str, t.Any],
    payment_intent_id: str,
    organization: Organization | None,
    event_ids: t.Collection[uuid.UUID],
) -> None:
    """Tell the organizer that the refund of a removed ticket failed.

    Call it only for the delivery that alerts (``is_refund_failure_delivery``), so one failure raises one
    alert. The Stripe account of the event identifies the organization. There is no ticket, so the alert names no
    event and no buyer. ``event_ids`` are the events of its sale records: staff need the permission on each (#1913).
    """
    refund_id = str(refund.get("id") or "")
    # An earlier delivery can have reported this failure while the ticket still existed.
    if Notification.objects.filter(
        notification_type=NotificationType.REFUND_FAILED, context__contains={"refund_id": refund_id}
    ).exists():
        return
    failure_reason = str(refund.get("failure_reason") or "")
    logger.error(
        "removed_ticket_refund_failed",
        payment_intent_id=payment_intent_id,
        organization_id=str(organization.pk) if organization else None,
        ticket_id=(refund.get("metadata") or {}).get("ticket_id"),
        refund_id=refund_id,
        status=refund.get("status"),
        failure_reason=failure_reason,
    )
    if organization is None:
        return
    currency = str(refund.get("currency") or "").upper()
    send_refund_failed(
        organization=organization,
        refund_id=refund_id,
        payment_intent_id=payment_intent_id,
        refund_amount=from_stripe_amount(int(refund.get("amount") or 0), currency),
        currency=currency,
        failure_reason=failure_reason,
        holder_name="",
        holder_email="",
        event_ids=event_ids,
    )


def report_failed_refunds(failures: list[FailedRefundRow], payment_intent_id: str) -> None:
    """Alert for each Refund row that this delivery moved to FAILED (#1507).

    - An ERROR log ``ticket_refund_failed`` per row (ids only), for the Loki ruler alert.
    - One staff notification per Stripe refund: the owners and the staff with ``manage_tickets``
      learn that the buyer did not get the money back.
    - A buyer notification per Payment that was REFUNDED before this delivery and is not REFUNDED
      at the end of it: the buyer got a "ticket refunded" email, so the buyer now hears that it
      failed, once per Payment, for the sum of its failed refunds. A new refund in the same batch can
      refund the Payment again; then the buyer hears nothing.

    Revel does not reverse an issued credit note. The staff notification says so.
    Runs inside the webhook's atomic block, like the unmatched-refund notification.
    """
    if not failures:
        return
    tickets = Ticket.objects.select_related("event__organization", "user").in_bulk(
        [f.payment.ticket_id for f in failures]
    )
    credit_notes: dict[uuid.UUID, list[str]] = {}
    for row_id, number in AttendeeInvoiceCreditNote.objects.filter(refunds__in=[f.row for f in failures]).values_list(
        "refunds", "credit_note_number"
    ):
        credit_notes.setdefault(row_id, []).append(number)

    staff_groups: dict[str, list[FailedRefundRow]] = {}
    buyer_corrections: dict[uuid.UUID, list[FailedRefundRow]] = {}
    for failure in failures:
        ticket = tickets[failure.payment.ticket_id]
        logger.error(
            "ticket_refund_failed",
            payment_id=str(failure.payment.id),
            payment_intent_id=payment_intent_id,
            organization_id=str(ticket.event.organization_id),
            event_id=str(ticket.event_id),
            ticket_id=str(ticket.id),
            refund_id=failure.refund.get("id"),
            status=failure.refund.get("status"),
            failure_reason=failure.refund.get("failure_reason"),
            previous_status=failure.previous_row_status,
            credit_note_issued=failure.row.pk in credit_notes,
        )
        staff_groups.setdefault(str(failure.refund.get("id") or ""), []).append(failure)
        # A later refund of the same batch may have refunded the Payment again: then no failure to report.
        if (
            failure.previous_payment_status == Payment.PaymentStatus.REFUNDED
            and failure.payment.status != Payment.PaymentStatus.REFUNDED
        ):
            buyer_corrections.setdefault(failure.payment.pk, []).append(failure)

    # One message per reopened Payment, whatever the number of refunds that stopped counting.
    for group in buyer_corrections.values():
        send_ticket_refund_failed(
            payment=group[0].payment, refund_amount=sum((f.row.amount for f in group), Decimal("0"))
        )

    for refund_id, group in staff_groups.items():
        first = group[0]
        # The refund can also cover tickets that were removed with an account: their money and their events count too.
        on_records = sale_record_refunds.refund_rows_on_records(first.refund, payment_intent_id)
        ticket = tickets[first.payment.ticket_id]
        send_refund_failed(
            organization=ticket.event.organization,
            refund_id=refund_id,
            payment_intent_id=payment_intent_id,
            refund_amount=sum((f.row.amount for f in group), Decimal("0"))
            + sum((row.amount for row in on_records), Decimal("0")),
            currency=first.row.currency,
            failure_reason=first.row.failure_reason,
            holder_name=staff_holder_name(ticket),
            holder_email=holder_email(ticket),
            ticket=ticket,
            credit_note_numbers=sorted({n for f in group for n in credit_notes.get(f.row.pk, [])}),
            # One refund of a series-pass charge can span several events (#1913).
            event_ids={tickets[f.payment.ticket_id].event_id for f in group}
            | {row.record.event_id for row in on_records if row.record.event_id},
        )


def notify_unmatched_refund(
    refund: dict[str, t.Any],
    candidates: list[Payment],
    payment_intent_id: str,
    removed: list[PlatformFeeRecord],
) -> None:
    """Raise a durable staff notification for a refund the matcher declined.

    Covers both decline paths — the non-uniform-batch refusal in Branch 3
    and the genuinely ambiguous Branch 5 — because both end the match with
    an empty result. Money moved in Stripe but nothing changed in Revel, so
    the log line alone leaves the organizer believing a ticket was refunded.

    Runs inside the webhook's atomic block on purpose: the Notification rows
    commit with the rest of the handler (and vanish with it if the handler
    raises), while the notification dispatcher defers its Celery ``.delay()``
    to ``on_commit``. Redelivery can't double-notify because the
    ``StripeWebhookEvent`` dedup row in :func:`handle_event` stops the whole
    handler from re-running.

    Args:
        refund: The Stripe refund object dict that could not be matched.
        candidates: All Payment rows on the intent.
        payment_intent_id: The Stripe payment intent id.
        removed: The records of the removed sales on the intent.
    """
    unrefunded = [p for p in candidates if p.status != Payment.PaymentStatus.REFUNDED]
    open_records = [r for r in removed if r.status != PlatformFeeRecord.Status.REFUNDED]
    if not unrefunded and not open_records:
        return  # every sale on the intent is already (fully) refunded — nothing to reconcile
    currency = (unrefunded or open_records)[0].currency
    send_refund_unmatched(
        payment_intent_id=payment_intent_id,
        refund_id=refund.get("id") or "",
        refund_amount=from_stripe_amount(int(refund.get("amount", 0)), currency),
        currency=currency,
        reason="non_uniform" if len(distinct_amounts(candidates)) > 1 else "ambiguous",
        candidates=unrefunded,
        removed=open_records,
    )
