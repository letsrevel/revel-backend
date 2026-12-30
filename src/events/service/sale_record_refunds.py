"""Refunds that Stripe reports for a sale whose payment was removed with its account.

The refund webhooks call this module after they looked for the live payment. A refund changes only the record: no
email to the buyer, no ``ticket.refunded`` event and no credit note.

Lock order: the live payments of the Stripe payment first, then the records. A refund that waited for a deletion
then finds the record that the deletion wrote.
"""

import typing as t
import uuid
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from events.models import Payment, PlatformFeeRecord, Refund, SaleRecordRefund
from events.service import refund_service
from events.utils.currency import from_stripe_amount, to_stripe_amount

_ZERO = Decimal("0")

Sale = Payment | PlatformFeeRecord


def _ticket_records(payment_intent_id: str) -> t.Any:
    """The ticket sales on this Stripe payment that can take a refund.

    A record from before the sale columns existed has no ``ticket_id`` and no refund rows, so a refund cannot be
    matched to it safely. It stays as it is.
    """
    return PlatformFeeRecord.objects.filter(
        stripe_payment_intent_id=payment_intent_id,
        source=PlatformFeeRecord.Source.TICKET,
        ticket_id__isnull=False,
    )


def _membership_records(payment_intent_id: str) -> t.Any:
    return PlatformFeeRecord.objects.filter(
        stripe_payment_intent_id=payment_intent_id,
        source=PlatformFeeRecord.Source.MEMBERSHIP,
        sold_at__isnull=False,
    )


def has_ticket_records(payment_intent_id: str) -> bool:
    """Whether a removed ticket sale is on this Stripe payment."""
    return bool(_ticket_records(payment_intent_id).exists())


def has_membership_record(payment_intent_id: str) -> bool:
    """Whether a removed membership payment is on this Stripe payment."""
    return bool(_membership_records(payment_intent_id).exists())


def lock_membership_record(payment_intent_id: str) -> PlatformFeeRecord | None:
    """The locked record of the removed membership payment, or None."""
    return t.cast(
        PlatformFeeRecord | None,
        _membership_records(payment_intent_id).select_for_update(of=("self",)).order_by("pk").first(),
    )


def _uuid_or_none(value: t.Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _known_rows_q(refund: dict[str, t.Any]) -> Q:
    """The copied refund rows of a Stripe refund: by its Stripe id, or by the row id that Revel put in it."""
    match = Q(pk=_uuid_or_none((refund.get("metadata") or {}).get("refund_id")))
    if refund.get("id"):
        match |= Q(stripe_refund_id=refund["id"])
    return match


def refund_rows_on_records(refund: dict[str, t.Any], payment_intent_id: str) -> list[SaleRecordRefund]:
    """The rows of a Stripe refund on sale records: one refund can cover kept and removed tickets."""
    records = _ticket_records(payment_intent_id)
    return list(SaleRecordRefund.objects.select_related("record").filter(_known_rows_q(refund), record__in=records))


def record_events_of_refund(refund: dict[str, t.Any], payment_intent_id: str) -> set[uuid.UUID]:
    """The events of the sale records that a refund belongs to: by its rows, or by the ticket that Revel put in it."""
    records = _ticket_records(payment_intent_id)
    rows = SaleRecordRefund.objects.filter(_known_rows_q(refund), record__in=records)
    ticket_id = _uuid_or_none((refund.get("metadata") or {}).get("ticket_id"))
    matched = records.filter(Q(pk__in=rows.values("record_id")) | Q(ticket_id=ticket_id))
    return set(matched.exclude(event_id=None).values_list("event_id", flat=True))


class RemovedSales:
    """The locked records of the removed ticket sales on one Stripe payment.

    Create it after the locks on the live payments, inside the same transaction.
    """

    def __init__(self, payment_intent_id: str) -> None:
        """Lock the records."""
        self.records: list[PlatformFeeRecord] = list(
            _ticket_records(payment_intent_id).select_for_update(of=("self",)).order_by("pk")
        )

    def move_known(self, refund: dict[str, t.Any], outcome: Refund.RefundStatus) -> bool:
        """Move the copied rows of ``refund`` to its Stripe status. Return whether there are any.

        The moves are those of a live refund: PENDING to SUCCEEDED, and both of them to FAILED, which is final.
        """
        if not self.records:
            return False
        rows = list(SaleRecordRefund.objects.filter(_known_rows_q(refund), record__in=self.records))
        by_id = {record.pk: record for record in self.records}
        for row in rows:
            before = row.status
            row.status = refund_service.next_refund_status(before, outcome)
            if row.status != before:
                row.succeeded_at = timezone.now() if row.status == Refund.RefundStatus.SUCCEEDED else None
            row.stripe_refund_id = row.stripe_refund_id or str(refund.get("id") or "")
            row.save(update_fields=["status", "succeeded_at", "stripe_refund_id", "updated_at"])
            if row.status != before:
                self._sync(by_id[row.record_id], reopen=outcome == Refund.RefundStatus.FAILED)
        return bool(rows)

    def names_record(self, refund: dict[str, t.Any]) -> bool:
        """Whether Revel created ``refund`` for the ticket of one of the records."""
        return self._named(refund) is not None

    def _named(self, refund: dict[str, t.Any]) -> PlatformFeeRecord | None:
        ticket_id = _uuid_or_none((refund.get("metadata") or {}).get("ticket_id"))
        return next((record for record in self.records if ticket_id and record.ticket_id == ticket_id), None)

    def named_first[T](self, refunds: list[tuple[dict[str, t.Any], T]]) -> list[tuple[dict[str, t.Any], T]]:
        """The refunds that name a ticket, then the others; unchanged when no sale was removed.

        :meth:`match_new` compares a refund without a ticket with everything that remains. So the refunds of
        one delivery whose ticket is known must count first, in whatever order Stripe lists them.
        """
        if not self.records:
            return refunds
        return sorted(refunds, key=lambda item: not (item[0].get("metadata") or {}).get("ticket_id"))

    def match_new(self, refund: dict[str, t.Any], payments: list[Payment]) -> list[Sale]:
        """The sales that a refund without a row belongs to, over the live payments and the records.

        Some tickets of this Stripe payment are gone, so an amount alone does not name a ticket:

        - A refund that names a ticket goes to that sale.
        - The only sale with a price takes any refund.
        - A refund of everything that remains goes to every sale that is still open.
        - Any other refund is unclear: an empty list, and the organizer gets the unmatched notice.
        """
        if named := self._named(refund):
            return [named]
        ticket_id = _uuid_or_none((refund.get("metadata") or {}).get("ticket_id"))
        for payment in payments:
            if (refund.get("id") and payment.stripe_refund_id == refund["id"]) or payment.ticket_id == ticket_id:
                return [payment]
        # A 0.00 payment of a group companion (#1770) can take no refund.
        sales: list[Sale] = [*payments, *self.records]
        priced = [sale for sale in sales if sale.amount > 0]
        still_open = [sale for sale in priced if self.remaining(sale) > 0]
        if len(priced) == 1:
            return still_open
        total = sum(to_stripe_amount(self.remaining(sale), sale.currency) for sale in still_open)
        return still_open if total == int(refund.get("amount") or 0) else []

    @staticmethod
    def remaining(sale: Sale) -> Decimal:
        """What can still be refunded: the amount without the refunds that did not fail."""
        if isinstance(sale, Payment):
            return refund_service.remaining_refundable(sale)
        return refund_service.amount_left(sale.amount, sale.refunds.all())

    def add(self, matched: list[Sale], refund: dict[str, t.Any], outcome: Refund.RefundStatus) -> None:
        """Add a refund row to each record in ``matched``: its remaining amount when the refund covers several sales."""
        for record in matched:
            if not isinstance(record, PlatformFeeRecord):
                continue
            SaleRecordRefund.objects.create(
                record=record,
                amount=self.remaining(record)
                if len(matched) > 1
                else from_stripe_amount(int(refund.get("amount") or 0), record.currency),
                currency=record.currency,
                status=outcome,
                succeeded_at=timezone.now() if outcome == Refund.RefundStatus.SUCCEEDED else None,
                stripe_refund_id=str(refund.get("id") or ""),
            )
            self._sync(record)

    @staticmethod
    def _sync(record: PlatformFeeRecord, *, reopen: bool = False) -> None:
        """Recompute the refund columns of ``record`` from its rows. The save also changes the report hash."""
        succeeded = [r for r in record.refunds.all() if r.status == Refund.RefundStatus.SUCCEEDED]
        total = sum((r.amount for r in succeeded), _ZERO)
        record.refund_amount = total or None
        record.refunded_at = max((r.succeeded_at for r in succeeded if r.succeeded_at), default=None)
        if total and total >= record.amount:
            record.status = PlatformFeeRecord.Status.REFUNDED
        elif reopen:
            record.status = PlatformFeeRecord.Status.SUCCEEDED
        record.save(update_fields=["refund_amount", "refunded_at", "status", "updated_at"])


def apply_membership_refunds(record: PlatformFeeRecord, succeeded_cents: int, *, may_reopen: bool) -> None:
    """Bring the locked record of a membership payment in line with the sum of its succeeded refunds.

    The amount only goes down when a refund failed (``may_reopen``): an old event can carry an older sum. A
    delivery that changes nothing does not move the refund date.
    """
    refunded = from_stripe_amount(succeeded_cents, record.currency)
    before = record.refund_amount or _ZERO
    if refunded == before or (refunded < before and not may_reopen):
        return
    record.refund_amount = refunded or None
    if refunded > before:
        record.refunded_at = timezone.now()
    elif not refunded:
        record.refunded_at = None  # a part that is left keeps its date: no money moved
    covered = refunded >= record.amount > 0
    record.status = PlatformFeeRecord.Status.REFUNDED if covered else PlatformFeeRecord.Status.SUCCEEDED
    record.save(update_fields=["refund_amount", "refunded_at", "status", "updated_at"])
