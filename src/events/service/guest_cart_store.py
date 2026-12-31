"""The online cart of a guest who confirms the email address before the payment (#2118).

The cart, with the names on the tickets, and the billing data stay out of the emailed link. They wait in the cache
under a random key, only as long as the token lives. The token has the key, so its length does not depend on the cart.
"""

import secrets
import typing as t
from datetime import timedelta
from uuid import UUID

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from ninja.errors import HttpError

from common.keys import signing_key, verification_keys
from events import schema
from events.models import Payment, Ticket
from events.service.day_member_guest_store import GUEST_TOKEN_LIFETIME
from events.service.pending_checkout import assert_reservation_payable

_RESERVATION_SALT = "events.guest_cart_store.reservation_id"
# How long a used link of a cart without a payment still finds its tickets. After that it says "order again".
_TICKET_IDS_LIFETIME = timedelta(days=30)


class StoredCart(t.NamedTuple):
    """What waits for the click."""

    payload: schema.GuestTicketJWTPayloadSchema
    billing_info: schema.BuyerBillingInfoSchema | None


def _cache_key(key: str) -> str:
    return f"guest-cart:{key}"


def _ticket_ids_key(jti: str) -> str:
    return f"guest-cart-tickets:{jti}"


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
    return _reservation_id(payload.jti, signing_key())


def _reservation_id(jti: str, key: str) -> UUID:
    digest = salted_hmac(_RESERVATION_SALT, jti, secret=key, algorithm="sha256").digest()
    return UUID(bytes=digest[:16], version=4)


def _earlier_reservation_ids(payload: schema.GuestTicketJWTPayloadSchema) -> list[UUID]:
    """The ids that an earlier click can have used: one for each key, as the key can rotate between two clicks."""
    return [_reservation_id(payload.jti, key) for key in verification_keys()]


def live_reservation(payload: schema.GuestTicketJWTPayloadSchema) -> UUID | None:
    """The reservation that an earlier click on this token made, while the guest can still pay it.

    The rules are those of the payment step, so the click never returns a reservation that this step refuses.
    """
    payments = list(
        Payment.objects.select_related("user").filter(
            reservation_id__in=_earlier_reservation_ids(payload),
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
    return payments[0].reservation_id


def remember_tickets(payload: schema.GuestTicketJWTPayloadSchema, ticket_ids: t.Iterable[UUID]) -> None:
    """Note the tickets that the click on this token created without a payment, for ``has_ticket``.

    Call it before the commit: the next click can start right after it. The ids of a click that rolls back match
    no ticket.
    """
    key = _ticket_ids_key(payload.jti)
    cache.set(key, list(ticket_ids), timeout=int(_TICKET_IDS_LIFETIME.total_seconds()))


def has_ticket(payload: schema.GuestTicketJWTPayloadSchema) -> bool:
    """Whether the cart of this token gave a ticket that is still valid. Other tickets of the guest do not count.

    It does not use the blacklist: ``flush_expired_tokens`` deletes the entry of an expired token.
    """
    without_payment = cache.get(_ticket_ids_key(payload.jti), [])
    return (
        Ticket.objects.filter(
            Q(payment__reservation_id__in=_earlier_reservation_ids(payload)) | Q(pk__in=without_payment)
        )
        .exclude(status=Ticket.TicketStatus.CANCELLED)
        .exclude(payment__status=Payment.PaymentStatus.PENDING)
        .exists()
    )
