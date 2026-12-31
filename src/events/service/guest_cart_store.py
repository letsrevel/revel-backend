"""The online cart of a guest who confirms the email address before the payment (#2118).

The cart, with the names on the tickets, and the billing data stay out of the emailed link. They wait in the cache
under a random key, only as long as the token lives. The token has the key, so its length does not depend on the cart.
"""

import secrets
import typing as t
from uuid import UUID

from django.core.cache import cache
from django.utils import timezone
from django.utils.crypto import salted_hmac
from ninja.errors import HttpError

from events import schema
from events.models import Payment, Ticket
from events.service.day_member_guest_store import GUEST_TOKEN_LIFETIME
from events.service.pending_checkout import assert_reservation_payable

_RESERVATION_SALT = "events.guest_cart_store.reservation_id"


class StoredCart(t.NamedTuple):
    """What waits for the click."""

    payload: schema.GuestTicketJWTPayloadSchema
    billing_info: schema.BuyerBillingInfoSchema | None


def _cache_key(key: str) -> str:
    return f"guest-cart:{key}"


def store(
    payload: schema.GuestTicketJWTPayloadSchema, billing_info: schema.BuyerBillingInfoSchema | None
) -> schema.GuestTicketJWTPayloadSchema:
    """Keep a cart until its confirmation.

    Args:
        payload: The token payload with the whole cart.
        billing_info: The billing data of the buyer, if any.

    Returns:
        The payload for the token: the same guest, event, expiry and ``jti``, with a key in the place of the cart.
    """
    key = secrets.token_urlsafe(24)
    entry = {
        "payload": payload.model_dump(mode="json"),
        "billing_info": billing_info.model_dump(mode="json") if billing_info else None,
    }
    cache.set(_cache_key(key), entry, timeout=int(GUEST_TOKEN_LIFETIME.total_seconds()))
    return schema.GuestTicketJWTPayloadSchema(
        user_id=payload.user_id,
        email=payload.email,
        event_id=payload.event_id,
        exp=payload.exp,
        jti=payload.jti,
        cart_key=key,
    )


def load(key: str) -> StoredCart | None:
    """The cart behind a key, or None when it is gone."""
    entry = cache.get(_cache_key(key))
    if entry is None:
        return None
    billing_info = entry["billing_info"]
    return StoredCart(
        payload=schema.GuestTicketJWTPayloadSchema.model_validate(entry["payload"]),
        billing_info=schema.BuyerBillingInfoSchema.model_validate(billing_info) if billing_info else None,
    )


def discard(key: str) -> None:
    """Delete a cart that was confirmed."""
    cache.delete(_cache_key(key))


def reservation_id_for(payload: schema.GuestTicketJWTPayloadSchema) -> UUID:
    """The reservation id of the click on this token, the same for every click.

    The id opens the public payment route, so it is a keyed hash: the ``jti`` alone does not give it. Do not log
    it next to the token.
    """
    digest = salted_hmac(_RESERVATION_SALT, payload.jti, algorithm="sha256").digest()
    return UUID(bytes=digest[:16], version=4)


def live_reservation(payload: schema.GuestTicketJWTPayloadSchema) -> UUID | None:
    """The reservation that an earlier click on this token made, while the guest can still pay it.

    The rules are those of the payment step, so the click never returns a reservation that this step refuses.
    """
    reservation_id = reservation_id_for(payload)
    payments = list(
        Payment.objects.select_related("user").filter(
            reservation_id=reservation_id,
            user_id=payload.user_id,
            user__guest=True,
            status=Payment.PaymentStatus.PENDING,
            ticket__status=Ticket.TicketStatus.PENDING,
            expires_at__gt=timezone.now(),
        )
    )
    if not payments:
        return None
    try:
        assert_reservation_payable(payments)
    except HttpError:  # the event is cancelled, or the guest is shut out
        return None
    return reservation_id
