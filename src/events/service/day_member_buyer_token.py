"""The signed link of a buyer without a login to the page of their tickets for other people (#2072)."""

from uuid import UUID

from django.core import signing

_SALT = "events.day_member.buyer"


def make_buyer_token(buyer_id: UUID, event_id: UUID) -> str:
    """The token for the page of one buyer and one event. It has no expiry."""
    return signing.dumps([str(buyer_id), str(event_id)], salt=_SALT)


def resolve_buyer_token(token: str) -> tuple[UUID, UUID] | None:
    """The ``(buyer_id, event_id)`` of a token, or None when the token is not valid."""
    try:
        buyer_id, event_id = signing.loads(token, salt=_SALT)
        return UUID(buyer_id), UUID(event_id)
    except signing.BadSignature, ValueError, TypeError:
        return None
