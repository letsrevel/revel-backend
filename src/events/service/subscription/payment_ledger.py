"""The payment list of an organization, together with the payments that account deletions removed."""

import typing as t
from dataclasses import dataclass
from uuid import UUID

from django.db.models import F, QuerySet

from events.models import (
    MembershipPayment,
    MembershipPaymentStatus,
    MembershipSubscription,
    MembershipSubscriptionPlan,
    Organization,
    PlatformFeeRecord,
)
from events.service import collected_money
from events.service.platform_fee_sources import read_together

#: The payment search fields that a sale record has too. A record has no member to search.
RECORD_SEARCH_FIELDS = ["stripe_invoice_id", "stripe_payment_intent_id"]


@dataclass(frozen=True)
class PaymentLedger:
    """Live membership payments and removed ones as one lazy list, newest first, for the paginator.

    ``live`` and ``records`` are the rows that match the filters. ``removed`` is every removed payment of the
    organization: a payment can be removed while a page is read, and then the page loads it from there.
    """

    live: QuerySet[MembershipPayment]
    records: QuerySet[PlatformFeeRecord]
    removed: QuerySet[PlatformFeeRecord]

    def _keys(self) -> QuerySet[t.Any]:
        """``(id, listed_at)`` of all rows, from one SQL statement. A record keeps the creation date in ``paid_at``."""
        return read_together(
            [
                self.live.annotate(listed_at=F("created_at")).values_list("id", "listed_at").order_by(),
                self.records.annotate(listed_at=F("paid_at")).values_list("id", "listed_at").order_by(),
            ]
        )

    def count(self) -> int:
        """The number of rows."""
        return self._keys().count()

    def __getitem__(self, page: slice) -> list[MembershipPayment]:
        """Load the rows of one page."""
        ids = [pk for pk, _listed_at in self._keys().order_by("-listed_at", "-id")[page]]
        # Live rows first: a row only moves from live to record, so a row that moves in between is still found.
        live = {payment.pk: payment for payment in self.live.filter(pk__in=ids)}
        removed = {record.pk: _removed_payment(record) for record in self.removed.filter(pk__in=ids)}
        rows = live | removed
        return [rows[pk] for pk in ids if pk in rows]


def with_removed_payments(
    organization: Organization,
    live: QuerySet[MembershipPayment],
    *,
    status: MembershipPaymentStatus | None = None,
    plan_id: UUID | None = None,
) -> PaymentLedger:
    """Add the removed payments of ``organization`` to its filtered ``live`` payment list.

    A record has no plan id, so a ``plan_id`` filter matches no removed payment.
    """
    removed = collected_money.membership_records(organization)
    records = removed
    if status is not None:
        records = records.filter(status=status)
    if plan_id is not None:
        records = records.none()
    return PaymentLedger(live=live, records=records, removed=removed)


def _removed_payment(record: PlatformFeeRecord) -> MembershipPayment:
    """An unsaved payment that shows ``record``, without the name.

    ``id=None`` keeps the subscription id and the plan id null, not a new random one. The period stays unset.
    """
    is_online = record.stripe_invoice_id or record.stripe_payment_intent_id
    plan = MembershipSubscriptionPlan(
        id=None,
        name=record.item_name,
        payment_method=MembershipSubscriptionPlan.PaymentMethod.ONLINE if is_online else "",
    )
    return MembershipPayment(
        id=record.pk,
        subscription=MembershipSubscription(id=None, plan=plan),
        status=record.status,
        amount=record.amount,
        currency=record.currency,
        created_at=record.paid_at,
        occurred_at=record.sold_at if record.sold_at != record.paid_at else None,
        platform_fee=record.platform_fee,
        platform_fee_net=record.platform_fee_net,
        platform_fee_vat=record.platform_fee_vat,
        platform_fee_vat_rate=record.platform_fee_vat_rate,
        platform_fee_reverse_charge=record.platform_fee_reverse_charge,
        refund_amount=record.refund_amount,
        refunded_at=record.refunded_at,
        stripe_invoice_id=record.stripe_invoice_id,
        stripe_payment_intent_id=record.stripe_payment_intent_id,
    )
