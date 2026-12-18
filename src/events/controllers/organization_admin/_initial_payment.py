"""Shared by the staff routes that create a subscription with an optional first payment."""

from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events import schema
from events.service.subscription.core import InitialPayment


def initial_payment_from_payload(
    payload: schema.SubscriptionCreateSchema | schema.RecordSubscriptionCreateSchema, recorded_by: RevelUser
) -> InitialPayment | None:
    """Build the first payment of a create payload, or ``None`` when it has no amount.

    Refuses (400, not a schema 422: the contract of the routes) a backdate without an amount.
    """
    if payload.initial_payment_occurred_at is not None and payload.initial_payment_amount is None:
        raise HttpError(400, str(_("initial_payment_occurred_at requires initial_payment_amount.")))
    if payload.initial_payment_amount is None:
        return None
    # The schema validator guarantees the currency is set with the amount.
    assert payload.initial_payment_currency is not None  # noqa: S101
    return InitialPayment(
        amount=payload.initial_payment_amount,
        currency=payload.initial_payment_currency,
        recorded_by=recorded_by,
        notes=payload.initial_payment_notes,
        occurred_at=payload.initial_payment_occurred_at,
    )
