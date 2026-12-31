"""The tokens in the emailed link that confirms a guest action: creation and decoding."""

import json
import typing as t
from decimal import Decimal
from uuid import UUID, uuid4

import jwt
import structlog
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from pydantic import TypeAdapter, ValidationError

from accounts.jwt import check_blacklist, create_token
from accounts.models import RevelUser
from common.exception_logging import error_summary
from common.keys import decode_jwt, signing_key, verification_keys
from events import schema
from events.models.checkbox import CheckboxAnswer
from events.service import day_member_guest_store as person_store
from events.service import guest_cart_store, guest_checkbox_service

if t.TYPE_CHECKING:
    from events.models import TicketAttribution
    from events.service.batch_ticket_service.context import CartGroup

logger = structlog.get_logger(__name__)


class _Utf8JSONEncoder(json.JSONEncoder):
    """Write non-ASCII text as UTF-8, without escape sequences.

    The emailed link has a length limit, and an escaped note, name or emoji takes 2 to 3 times the space.
    """

    def __init__(self, **kwargs: t.Any) -> None:
        super().__init__(**{**kwargs, "ensure_ascii": False})


def _sign(payload: schema.GuestRSVPJWTPayloadSchema | schema.GuestTicketJWTPayloadSchema) -> str:
    """Sign the payload of a guest token."""
    return create_token(
        payload.model_dump(mode="json"), signing_key(), settings.JWT_ALGORITHM, json_encoder=_Utf8JSONEncoder
    )


def create_guest_rsvp_token(
    user: RevelUser,
    event_id: UUID,
    answer: t.Literal["yes", "no", "maybe"],
    note: str = "",
    checkbox_answers: list[CheckboxAnswer] | None = None,
    event_token_id: str | None = None,
) -> str:
    """Create JWT token for guest RSVP confirmation.

    Args:
        user: The guest user
        event_id: Event ID to RSVP to
        answer: RSVP answer
        note: Optional RSVP note to carry through to confirmation
        checkbox_answers: The checked entries of a "yes" (#2071), also when empty. None: a token without answers.
        event_token_id: The invitation link that the click claims (#2118)

    Returns:
        JWT token string
    """
    payload = schema.GuestRSVPJWTPayloadSchema(
        user_id=user.id,
        email=user.email,
        event_id=event_id,
        answer=answer,
        note=note,
        checkboxes=guest_checkbox_service.event_ticks(checkbox_answers or []),
        checkbox_answered_at=None if checkbox_answers is None else timezone.now(),
        event_token_id=event_token_id,
        exp=timezone.now() + person_store.GUEST_TOKEN_LIFETIME,
        jti=str(uuid4()),
    )
    token = _sign(payload)
    logger.info("guest_rsvp_token_created", user_id=str(user.id), event_id=str(event_id), answer=answer)
    return token


def create_guest_ticket_token(
    user: RevelUser,
    event_id: UUID,
    tier_id: UUID | None = None,
    tickets: list[schema.TicketPurchaseItem] | None = None,
    pwyc_amount: Decimal | None = None,
    discount_code: str | None = None,
    *,
    accessible_required: bool = False,
    price_category_id: UUID | None = None,
    guest_session: str | None = None,
    groups: "list[CartGroup] | None" = None,
    attribution: "TicketAttribution | None" = None,
    checkbox_answers: list[CheckboxAnswer] | None = None,
    note: str = "",
    pronouns: schema.GuestPronouns | None = None,
    event_token_id: str | None = None,
    stored: bool = False,
    billing_info: schema.BuyerBillingInfoSchema | None = None,
) -> str:
    """Create JWT token for guest ticket purchase confirmation.

    Which carts confirm by email: see :class:`~events.schema.GuestTicketJWTPayloadSchema`.

    Supports two construction forms (#846), mirroring ``BatchTicketService``:

    - **Single-tier form** (legacy): pass ``tier_id``/``tickets``. The minted token
      carries the v1 flat fields at the top level — exactly what every pre-#846
      token looked like. No route mints it any more (guest checkout always builds a cart); kept so tests can
      mint the v1 shape that ``confirm_guest_action`` must keep decoding for in-flight tokens.
    - **Cart form**: pass ``groups`` (one
      :class:`~events.service.batch_ticket_service.context.CartGroup` per tier).
      The token instead carries ``groups``; the flat fields stay at their defaults.

    Exactly one of ``tier_id`` / ``groups`` must be given.

    ``attribution`` (#922) rides in the token so the tickets created on the
    confirmation click carry the tags the buyer arrived with.

    Args:
        user: The guest user.
        event_id: Event ID.
        tier_id: Ticket tier ID — single-tier form only.
        tickets: List of ticket purchase items with guest_name and optional seat_id —
            single-tier form only.
        pwyc_amount: Optional PWYC amount — single-tier form only (the cart form
            carries it per group, on ``CartGroup.pwyc_amount``).
        discount_code: Optional discount code string. Cart-level either way — a
            multi-tier cart's code is not per group, matching
            ``MultiTierCheckoutPayload``/``GuestMultiTierCheckoutPayload``.
        accessible_required: Single-tier form only (per group in the cart form).
        price_category_id: Single-tier form only (per group in the cart form).
        guest_session: Hold-owner session id captured at checkout, embedded in the
            token so confirm-time assignment consumes the buyer's own holds even
            when the confirmation link is opened on a different device.
        groups: The cart's groups — cart form only.
        attribution: Sanitised campaign tags to stamp on the tickets at confirm time.
        checkbox_answers: The checked entries of the cart (#2071), also when empty — cart form only. None: a
            token like the ones from before the checkboxes.
        note: The buyer's note (#2116) — cart form only.
        pronouns: The typed pronouns and the guest's own ticket (#2117) — cart form only.
        event_token_id: The invitation link that the click claims (#2118) — cart form only.
        stored: Keep the cart in ``guest_cart_store``, with only a key in the token (#2118) — cart form only.
        billing_info: The billing data to keep with a ``stored`` cart. It is never in the token.

    Returns:
        JWT token string.

    Raises:
        TypeError: If neither, or both, of ``tier_id``/``groups`` are given, or the
            single-tier form is missing ``tickets``.
    """
    if (tier_id is None) == (not groups):
        raise TypeError("exactly one of tier_id or groups is required")

    if groups:
        group_payloads = [
            schema.GuestCheckoutGroupPayload(
                tier_id=g.tier.id,
                # None ("no name given") travels as "" in the token; confirm maps it back.
                tickets=[
                    schema.GuestTicketItemPayload(guest_name=item.guest_name or "", seat_id=item.seat_id)
                    for item in g.items
                ],
                pwyc_amount=g.pwyc_amount,
                price_category_id=g.price_category_id,
                accessible_required=g.accessible_required,
                checkboxes=guest_checkbox_service.tier_ticks(checkbox_answers or [], g.tier.id),
                persons=person_store.positions(g),
            )
            for g in groups
        ]
        payload = schema.GuestTicketJWTPayloadSchema(
            user_id=user.id,
            email=user.email,
            event_id=event_id,
            discount_code=discount_code,
            guest_session=guest_session,
            groups=group_payloads,
            attribution=attribution,
            checkboxes=guest_checkbox_service.event_ticks(checkbox_answers or []),
            checkbox_answered_at=None if checkbox_answers is None else timezone.now(),
            persons_key=person_store.store(groups),
            note=note,
            pronouns=pronouns,
            event_token_id=event_token_id,
            exp=timezone.now() + person_store.GUEST_TOKEN_LIFETIME,
            jti=str(uuid4()),
        )
        if stored:
            payload = guest_cart_store.store(payload, billing_info)
        log_tier_ids = [str(g.tier.id) for g in groups]
        log_ticket_count = sum(len(g.items) for g in groups)
    else:
        if tickets is None:
            raise TypeError("tickets is required in the single-tier form")
        # Convert TicketPurchaseItem to GuestTicketItemPayload for JWT storage
        # None ("no name given") travels as "" in the token; confirm maps it back.
        ticket_payloads = [
            schema.GuestTicketItemPayload(guest_name=item.guest_name or "", seat_id=item.seat_id) for item in tickets
        ]
        payload = schema.GuestTicketJWTPayloadSchema(
            user_id=user.id,
            email=user.email,
            event_id=event_id,
            tier_id=tier_id,
            pwyc_amount=pwyc_amount,
            discount_code=discount_code,
            tickets=ticket_payloads,
            accessible_required=accessible_required,
            price_category_id=price_category_id,
            guest_session=guest_session,
            attribution=attribution,
            exp=timezone.now() + person_store.GUEST_TOKEN_LIFETIME,
            jti=str(uuid4()),
        )
        log_tier_ids = [str(tier_id)]
        log_ticket_count = len(tickets)

    token = _sign(payload)
    logger.info(
        "guest_ticket_token_created",
        user_id=str(user.id),
        event_id=str(event_id),
        tier_ids=log_tier_ids,
        ticket_count=log_ticket_count,
    )
    return token


def _claims_of_expired_stored_cart(token: str) -> dict[str, t.Any] | None:
    """The claims of an expired token, if it belongs to a stored cart. The signature and the audience are checked."""
    try:
        claims = decode_jwt(
            token,
            verification_keys(),
            algorithms=[settings.JWT_ALGORITHM],
            audience=settings.JWT_AUDIENCE,
            options={"verify_exp": False},
        )
    except jwt.PyJWTError:
        return None
    return claims if claims.get("type") == "guest_ticket" and claims.get("cart_key") else None


def validate_and_decode_guest_token(token: str) -> schema.GuestActionPayload:
    """Validate and decode guest action JWT token using discriminated union.

    Args:
        token: JWT token string

    Returns:
        Validated payload (either GuestRSVPJWTPayloadSchema or GuestTicketJWTPayloadSchema)

    Raises:
        HttpError: If token is invalid, expired, or blacklisted

    The token of a stored cart (``cart_key``, #2118) is returned also when it is used or expired: a repeated click
    can still get its reservation. ``confirm_guest_tickets`` checks both before it creates anything.
    """
    # Decode JWT manually
    try:
        raw_payload = decode_jwt(
            token, verification_keys(), algorithms=[settings.JWT_ALGORITHM], audience=settings.JWT_AUDIENCE
        )
    except jwt.ExpiredSignatureError:
        logger.warning("guest_token_validation_expired")
        expired_claims = _claims_of_expired_stored_cart(token)
        if expired_claims is None:
            raise HttpError(400, str(_("Token has expired.")))
        raw_payload = expired_claims
    except jwt.PyJWTError:
        logger.warning("guest_token_validation_failed")
        raise HttpError(400, str(_("Invalid token.")))

    # Validate with discriminated union
    try:
        adapter: TypeAdapter[schema.GuestActionPayload] = TypeAdapter(schema.GuestActionPayload)
        payload: schema.GuestActionPayload = adapter.validate_python(raw_payload)
    except ValidationError as e:
        logger.warning("guest_payload_validation_failed", error=error_summary(e))
        raise HttpError(400, str(_("Invalid token payload.")))

    if not (isinstance(payload, schema.GuestTicketJWTPayloadSchema) and payload.cart_key):
        check_blacklist(payload.jti)
    logger.info("guest_token_validated", user_id=str(payload.user_id), event_id=str(payload.event_id))
    return payload
