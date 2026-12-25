"""Keep the platform fees of the payments that an account deletion removes.

The platform fee invoice, the referral payout and the operator fee totals read payments. These records hold
the fee data of the removed ones.
"""

import typing as t

import structlog
from django.db import transaction
from django.db.models import Q

from events.models import MembershipPayment, MembershipSubscription, Payment, PlatformFeeRecord

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events.service.account_deletion_service import KeptHoldings

logger = structlog.get_logger(__name__)

# The same values on Payment and MembershipPayment.
_FEE_STATUSES = (PlatformFeeRecord.Status.SUCCEEDED, PlatformFeeRecord.Status.REFUNDED)


def _record(
    payment: Payment | MembershipPayment,
    *,
    source: PlatformFeeRecord.Source,
    organization_id: t.Any,
    stripe_invoice_id: str = "",
) -> PlatformFeeRecord:
    """The unsaved record of ``payment``. It copies no name, email address or user id."""
    return PlatformFeeRecord(
        id=payment.pk,
        organization_id=organization_id,
        source=source,
        status=payment.status,
        paid_at=payment.created_at,
        amount=payment.amount,
        currency=payment.currency,
        platform_fee=payment.platform_fee,
        platform_fee_net=payment.platform_fee_net,
        platform_fee_vat=payment.platform_fee_vat,
        platform_fee_vat_rate=payment.platform_fee_vat_rate,
        platform_fee_reverse_charge=payment.platform_fee_reverse_charge,
        refund_amount=payment.refund_amount,
        stripe_payment_intent_id=payment.stripe_payment_intent_id or "",
        stripe_invoice_id=stripe_invoice_id,
    )


def _ticket_records(user: "RevelUser", kept: "KeptHoldings | None") -> list[PlatformFeeRecord]:
    """Records of the ticket payments that the deletion removes.

    ``release_capacity_of_account`` holds the row locks of all of them, also of the payments of ``user`` for
    tickets of other persons.
    """
    payments = Payment.objects.filter(
        Q(user=user) | Q(ticket__user=user), platform_fee__gt=0, status__in=_FEE_STATUSES
    ).select_related("ticket__event")
    if kept:
        payments = payments.exclude(ticket_id__in=kept.ticket_ids)
    return [
        _record(
            payment,
            source=PlatformFeeRecord.Source.TICKET,
            organization_id=payment.ticket.event.organization_id,
        )
        for payment in payments
    ]


def _membership_records(user: "RevelUser") -> list[PlatformFeeRecord]:
    """Records of the membership payments of ``user``, read under row locks.

    The locks are the payments, then the subscriptions of the account, each in pk order. The refund webhook
    and the delete cascade take a payment before its subscription. The invoice webhook inserts a renewal
    while it holds the subscription, so the second read of the payments sees every committed renewal. It also
    locks them, so a refund that holds a new renewal commits before the copy.
    """
    payments = MembershipPayment.objects.filter(subscription__user=user)
    list(payments.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    list(
        MembershipSubscription.objects.select_for_update(of=("self",))
        .filter(user=user)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return [
        _record(
            payment,
            source=PlatformFeeRecord.Source.MEMBERSHIP,
            organization_id=payment.subscription.organization_id,
            stripe_invoice_id=payment.stripe_invoice_id,
        )
        for payment in payments.filter(platform_fee__gt=0, status__in=_FEE_STATUSES)
        .select_related("subscription")
        .select_for_update(of=("self",))
        .order_by("pk")
    ]


@transaction.atomic
def record_fees_of_removed_payments(user: "RevelUser", kept: "KeptHoldings | None") -> int:
    """Write a :class:`PlatformFeeRecord` for each fee-bearing payment that deleting ``user`` removes.

    Call it inside the deletion transaction, after ``release_capacity_of_account`` and the hand-back of the
    register subscriptions, and before the cascade. Succeeded and refunded payments with a fee count.

    Args:
        user: The account that is deleted or erased.
        kept: The holdings that stay with an erased account; their payments stay too. None for a full delete.

    Returns:
        The number of payments that were recorded.
    """
    records = _ticket_records(user, kept) + _membership_records(user)
    PlatformFeeRecord.objects.bulk_create(records, ignore_conflicts=True)
    logger.info("platform_fee_records_written", user_id=str(user.pk), count=len(records))
    return len(records)
