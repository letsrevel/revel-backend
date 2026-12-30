"""Guest user service layer for events."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import jwt
import structlog
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError
from pydantic import TypeAdapter, ValidationError

from accounts.jwt import check_blacklist, consume_one_shot_token, create_token
from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from common.exception_logging import error_summary
from common.keys import decode_jwt, signing_key, verification_keys
from common.utils import on_commit_independent
from events import models, schema
from events.exceptions import GuestAccountExistsError, GuestCartTooLargeError, GuestEmailConfirmationRequired
from events.models.checkbox import CheckboxAnswer
from events.schema.checkbox import CheckboxAnswerInput
from events.service import checkbox_service, guest_checkbox_service
from events.service import day_member_guest_store as person_store
from events.service.event_manager import EventManager, UserIsIneligibleError, assert_event_takes_rsvps

if t.TYPE_CHECKING:
    from events.models import TicketAttribution
    from events.service.attendee_vat_service import BuyerVATContext
    from events.service.batch_ticket_service.context import CartGroup

logger = structlog.get_logger(__name__)

# Ceiling on the guest confirmation JWT, which travels in the emailed link's query
# string. Kept well under the ~8 KB total-URL limit the strictest mainstream servers,
# mail clients and link scanners enforce, leaving room for the frontend origin, the
# path and any tracking wrapper the buyer's mail provider adds.
_GUEST_TOKEN_MAX_CHARS = 4096


def _request_language() -> str:
    """The active request language, limited to a supported ``settings.LANGUAGES`` code."""
    supported = {code for code, _name in settings.LANGUAGES}
    language = translation.get_language() or ""
    for candidate in (language, language.split("-")[0].lower()):
        if candidate in supported:
            return candidate
    return str(settings.LANGUAGE_CODE)


def get_or_create_guest_user(email: str, first_name: str = "", last_name: str = "") -> RevelUser:
    """Get existing guest user or create a new one.

    Args:
        email: User's email address
        first_name: User's first name
        last_name: User's last name

    Returns:
        Guest user instance. A new guest's ``language`` is the request's active language so the
        Celery confirmation email (which has no request) renders in it; an existing guest's is
        never overwritten (anonymous endpoint).

    Raises:
        GuestAccountExistsError: 400 with ``code`` if a non-guest user with this email exists.
        HttpError: 403 if the email is globally banned or the existing guest account is inactive.
    """
    from accounts.service.global_ban_service import BAN_ERROR_MESSAGE, is_email_globally_banned

    # Normalize email to lowercase for case-insensitive matching
    email = email.lower()

    # Reject globally-banned emails before minting a guest row — otherwise a ban could
    # be bypassed by creating a guest account (and later converting it via password reset).
    if is_email_globally_banned(email):
        logger.warning("guest_user_creation_blocked_banned_email")
        raise HttpError(403, str(BAN_ERROR_MESSAGE))

    # Check if user exists (case-insensitive)
    existing_user = RevelUser.objects.filter(email__iexact=email).first()

    if existing_user is None:
        user = RevelUser.objects.create(
            username=email,
            email=email,
            first_name=first_name,
            last_name=last_name,
            guest=True,
            email_verified=False,
            is_active=True,  # Guest users need to be active to access their tickets/RSVPs
            password=make_password(None),  # Unusable password
            language=_request_language(),
        )
        logger.info("guest_user_created", user_id=str(user.id))
        return user

    if not existing_user.guest:
        # Non-guest user exists, reject
        logger.warning("guest_user_creation_blocked_existing_account", user_id=str(existing_user.id))
        raise GuestAccountExistsError()

    # A deactivated (e.g. banned) guest must not get a fresh confirmation link or a hold.
    if not existing_user.is_active:
        logger.warning("guest_user_creation_blocked_inactive_account", user_id=str(existing_user.id))
        raise HttpError(403, str(BAN_ERROR_MESSAGE))

    # Guest user already exists — keep existing names (and language) to prevent overwrite by
    # third parties: these endpoints are anonymous, anyone can submit a guest's email.
    # Per-ticket guest_name is captured separately in the JWT payload.
    return existing_user


def claim_invitation_link(user: RevelUser, event: models.Event, event_token: models.EventToken | None) -> None:
    """Claim an invitation link carried by a guest request, if it is for this event.

    The guest counterpart of the join page's ``POST /events/claim-invitation/{token}``,
    which requires a login: a guest sends the same token as ``X-Event-Token`` and gets
    the same ``EventInvitation``. All token rules are ``tokens.claim_invitation``'s —
    read-only tokens, expiry and ``max_uses`` are enforced there. For a returning guest
    it adds the token's tiers and turns on its waivers; a repeat claim that changes
    nothing is a no-op. A token for another event is ignored. Must run AFTER the
    guest user row exists and BEFORE any eligibility or tier-access check, which is
    where the resulting invitation is consulted.

    Args:
        user: The guest user.
        event: The event being RSVP'd to or purchased for.
        event_token: The token resolved from the request, if any.
    """
    from events.service.tokens import claim_invitation

    if event_token is None or event_token.event_id != event.id:
        return
    # claim_invitation locks the token row (select_for_update) — needs a transaction.
    with transaction.atomic():
        # The account row before every other row lock (#1476): the claim locks the token and the guest's
        # invitation, and a deletion of the account locks the account row and then deletes that invitation.
        # A checkout takes the account lock later (create_batch), so it must come first here.
        lock_account_for_checkout(user)
        claim_invitation(user, event_token.pk, greeting=user.email)


def create_guest_rsvp_token(
    user: RevelUser,
    event_id: UUID,
    answer: t.Literal["yes", "no", "maybe"],
    note: str = "",
    checkbox_answers: list[CheckboxAnswer] | None = None,
) -> str:
    """Create JWT token for guest RSVP confirmation.

    Args:
        user: The guest user
        event_id: Event ID to RSVP to
        answer: RSVP answer
        note: Optional RSVP note to carry through to confirmation
        checkbox_answers: The checked entries of a "yes" (#2071), also when empty. None: a token without answers.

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
        exp=timezone.now() + timedelta(hours=1),
        jti=str(uuid4()),
    )
    token = create_token(payload.model_dump(mode="json"), signing_key(), settings.JWT_ALGORITHM)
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
) -> str:
    """Create JWT token for guest ticket purchase confirmation.

    Only used for non-online-payment tickets (free/offline/at-the-door).
    Online payment tickets go directly to Stripe without email confirmation.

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
            exp=timezone.now() + person_store.GUEST_TOKEN_LIFETIME,
            jti=str(uuid4()),
        )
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
            exp=timezone.now() + timedelta(hours=1),
            jti=str(uuid4()),
        )
        log_tier_ids = [str(tier_id)]
        log_ticket_count = len(tickets)

    token = create_token(payload.model_dump(mode="json"), signing_key(), settings.JWT_ALGORITHM)
    logger.info(
        "guest_ticket_token_created",
        user_id=str(user.id),
        event_id=str(event_id),
        tier_ids=log_tier_ids,
        ticket_count=log_ticket_count,
    )
    return token


def validate_and_decode_guest_token(token: str) -> schema.GuestActionPayload:
    """Validate and decode guest action JWT token using discriminated union.

    Args:
        token: JWT token string

    Returns:
        Validated payload (either GuestRSVPJWTPayloadSchema or GuestTicketJWTPayloadSchema)

    Raises:
        HttpError: If token is invalid, expired, or blacklisted
    """
    # Decode JWT manually
    try:
        raw_payload = decode_jwt(
            token, verification_keys(), algorithms=[settings.JWT_ALGORITHM], audience=settings.JWT_AUDIENCE
        )
    except jwt.ExpiredSignatureError:
        logger.warning("guest_token_validation_expired")
        raise HttpError(400, str(_("Token has expired.")))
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

    check_blacklist(payload.jti)
    logger.info("guest_token_validated", user_id=str(payload.user_id), event_id=str(payload.event_id))
    return payload


def _guest_rsvp_response() -> schema.GuestActionResponseSchema:
    """The one answer to a guest RSVP request, so no request can be told from another."""
    return schema.GuestActionResponseSchema(message=str(_("Please check your email to confirm your RSVP")))


def _send_guest_rsvp_link(
    user: RevelUser,
    event: models.Event,
    answer: models.EventRSVP.RsvpStatus,
    note: str,
    checkbox_answers: list[CheckboxAnswer] | None = None,
) -> None:
    """Email the link that confirms a guest RSVP, after the commit.

    The response to a "no" or "maybe" is the same for every address, and some get no email. So a mail queue
    error is logged and does not change it.
    """
    from events.tasks import send_guest_rsvp_confirmation

    # Create JWT token for confirmation (convert Status enum to string literal)
    answer_str = t.cast(t.Literal["yes", "no", "maybe"], answer.value)
    token = create_guest_rsvp_token(user, event.id, answer_str, note=note, checkbox_answers=checkbox_answers)

    def send() -> None:
        send_guest_rsvp_confirmation.delay(user.email, token, event.name)

    if answer == models.EventRSVP.RsvpStatus.YES:
        transaction.on_commit(send)
    else:
        on_commit_independent(send, "guest_rsvp_dispatch_failed", user_id=str(user.id), event_id=str(event.id))


def handle_unreachable_guest_rsvp(
    event_id: UUID, answer: models.EventRSVP.RsvpStatus, email: str, note: str = ""
) -> schema.GuestActionResponseSchema:
    """Answer a guest "no" or "maybe" for an event that the request cannot open.

    The event can be unknown or hidden, for example because the invitation link has ended. The response is the
    same for every event id and every address. A guest who said yes gets the confirmation email. Nothing is saved,
    no guest is created and no link is claimed.

    Args:
        event_id: The event id in the request.
        answer: "no" or "maybe".
        email: Guest email.
        note: Optional RSVP note. It is dropped if the event does not accept notes.

    Returns:
        The same response as for an accepted RSVP request.
    """
    yes = (
        models.EventRSVP.objects.filter(
            event_id=event_id,
            status=models.EventRSVP.RsvpStatus.YES,
            user__email__iexact=email,
            user__guest=True,
            user__is_active=True,
            event__is_template=False,
            # The confirmation can only save the answer on an event that takes guest RSVPs.
            event__can_attend_without_login=True,
            event__requires_ticket=False,
        )
        .select_related("user", "event")
        .first()
    )
    if yes is not None:
        _send_guest_rsvp_link(yes.user, yes.event, answer, note if yes.event.accept_rsvp_notes else "")
    return _guest_rsvp_response()


@transaction.atomic
def handle_guest_rsvp(
    event: models.Event,
    answer: models.EventRSVP.RsvpStatus,
    email: str,
    first_name: str,
    last_name: str,
    note: str = "",
    event_token: models.EventToken | None = None,
    checkbox_answers: t.Sequence[CheckboxAnswerInput] = (),
) -> schema.GuestActionResponseSchema:
    """Handle guest RSVP request (business logic extracted from controller).

    Args:
        event: Event object
        answer: RSVP answer
        email: Guest email
        first_name: Guest first name
        last_name: Guest last name
        note: Optional RSVP note (rejected if the event doesn't accept notes)
        event_token: Invitation link carried by the request, claimed for the guest
            before eligibility is checked (see :func:`claim_invitation_link`)
        checkbox_answers: Answers to the boxes of the event (#2071). Read only for a "yes", for every address.

    A person who said yes can always change to no or maybe, also when the rules refuse everyone else. The caller
    is anonymous, so the answer must not show who said yes: a refused "no" or "maybe" gets the same response as an
    accepted one, but nothing is saved and no email goes out. The invitation link is claimed only when the rules
    accept the answer, for every address: the email to a person who said yes does not need it.

    Returns:
        Response with confirmation message

    Raises:
        HttpError: If event doesn't allow guest access, or doesn't accept notes but one was provided
        UserIsIneligibleError: If the event needs a ticket, or the eligibility checks refuse a "yes"
        CheckboxError: A "yes" does not accept a required box, or an answer does not fit the current boxes
        GuestAccountExistsError: 400 with ``code`` if the email belongs to a non-guest account.
    """
    # Check if event allows guest access
    if not event.can_attend_without_login:
        raise HttpError(400, str(_("This event requires login to RSVP.")))

    if note and not event.accept_rsvp_notes:
        raise HttpError(400, str(_("This event does not accept RSVP notes.")))

    assert_event_takes_rsvps(event)

    response = _guest_rsvp_response()
    says_yes = answer == models.EventRSVP.RsvpStatus.YES
    entries: list[CheckboxAnswer] | None = None
    try:
        with transaction.atomic():  # a refusal keeps no guest, invitation or link use
            user = get_or_create_guest_user(email, first_name, last_name)
            claim_invitation_link(user, event, event_token)

            # Check eligibility (without creating RSVP yet), for every address alike.
            manager = EventManager(user, event)
            manager.check_eligibility(raise_on_false=True, skip_availability=not says_yes)
            if says_yes:  # also for a repeated "yes": the answer must not show who said yes
                scope = checkbox_service.CheckboxScope.for_event(event)
                entries = checkbox_service.check_answers([checkbox_service.AnsweredList(checkbox_answers, [scope])])
                guest_checkbox_service.store_shown_texts(entries)
    except UserIsIneligibleError:
        # The exception for a person who said yes comes after the rollback, so the link use never depends on it.
        # No exception for a new "yes": the answer would show it.
        if says_yes:
            raise
        if not manager.has_yes_rsvp():
            return response

    _send_guest_rsvp_link(user, event, answer, note, entries)

    return response


def _tier_label(tier: models.TicketTier) -> str:
    """Tier name for the guest confirmation, marked as a group when it admits several people (#1770)."""
    if tier.people_per_ticket > 1:
        return str(
            _("%(tier)s (group ticket for %(size)s people)") % {"tier": tier.name, "size": tier.people_per_ticket}
        )
    return tier.name


def _cart_tier_name_summary(groups: "list[CartGroup]", max_length: int = 120) -> str:
    """Build the confirmation email's ``tier_name`` context var for a guest cart (#846).

    A single-group cart keeps the exact string the template has always shown (just
    that one tier's name). A multi-group cart lists every tier name, comma-joined and
    capped — the template only needs a human-readable label for the sentence "You've
    requested a ticket for {event} ({tier_name})", not a full itemization.

    Args:
        groups: The cart's groups, in cart order.
        max_length: Truncation ceiling so a 20-tier cart can't blow up the subject/body.

    Returns:
        The tier-name label for the email.
    """
    names = ", ".join(_tier_label(group.tier) for group in groups)
    if len(groups) == 1:
        return names
    if len(names) > max_length:
        names = names[: max_length - 1].rstrip() + "…"
    return names


def handle_guest_ticket_checkout(
    event: models.Event,
    groups: "list[CartGroup]",
    email: str,
    first_name: str,
    last_name: str,
    *,
    discount_code: str | None = None,
    billing_info: "schema.BuyerBillingInfoSchema | None" = None,
    guest_session: str | None = None,
    event_token: models.EventToken | None = None,
    attribution: "TicketAttribution | None" = None,
    checkbox_answers: list[CheckboxAnswerInput] | None = None,
) -> schema.GuestCheckoutResponseSchema:
    """Handle guest ticket checkout request, spanning as many tiers as the cart holds (#846).

    Ordering is load-bearing (#846 review fix): the guest-access gate must run
    BEFORE any guest ``RevelUser`` row is created and before the discount code is
    validated — running either first would (a) create a guest account for an
    attacker-supplied email even when the event requires login, and (b) turn "an
    account with this email already exists" into an account-existence oracle
    answered *before* the login-required 400. The eligibility check runs right
    after user creation (``EventManager`` needs a real user) and before the
    discount/PWYC validation. This function alone owns that order — callers pass
    a raw discount code string, never a pre-validated ``DiscountCode``.

    Args:
        event: Event object.
        groups: One :class:`~events.service.batch_ticket_service.context.CartGroup`
            per tier in the cart. Tiers are resolved by the caller; validation
            (cart shape, PWYC, zone, discount, eligibility) all happens here.
        email: Guest email.
        first_name: Guest first name.
        last_name: Guest last name.
        discount_code: Optional discount code string. Validated here (cart-aware,
            via ``discount_code_service.validate_cart_discount`` — the same helper
            the authenticated multi-tier endpoint uses), after eligibility.
        billing_info: Optional buyer billing info for attendee invoicing.
        guest_session: Resolved guest-hold session id (seat holds are owned by it).
        event_token: Invitation link carried by the request, claimed for the guest
            before eligibility and tier access are checked (see :func:`claim_invitation_link`).
        attribution: Sanitised campaign tags (#922). Stamped on the tickets now
            (ONLINE) or carried in the confirmation token until they are created.
        checkbox_answers: Answers to the boxes of the event (#2071); those of a tier are on its ``CartGroup``.

    Returns:
        GuestCheckoutResponseSchema. Non-online carts, and online carts the buyer zeroed
        (100% code, or PWYC plus a code; #1430): `message` (email confirmation sent, nothing is
        created until the link is clicked). Paid online carts: `requires_payment=True`
        and a `reservation_id` (#632) — the caller must then POST the guest
        `checkout-session` endpoint to obtain the Stripe `checkout_url`. Their PENDING
        tickets record `unconfirmed_guest=True`.

    A refused checkout saves nothing: no guest account, no invitation, no link use. Every cart runs the checks of
    ``create_batch`` here. For a cart that is not online, the tickets the address already holds and its
    earlier uses of the code do not count here, because the caller is anonymous; :func:`confirm_guest_action`
    counts them.

    Raises:
        HttpError: If event doesn't allow guest access, the event is RSVP-only (400), the
            cart is malformed or over a per-person limit, the tier is sold out (429), a seat is
            sold (400) or held by another buyer (409), tier issues, or eligibility checks fail.
        GuestAccountExistsError: 400 with ``code`` if the email belongs to a non-guest account.
        GuestCartTooLargeError: 400 with ``code`` if (non-online carts) the confirmation
            token would exceed ``_GUEST_TOKEN_MAX_CHARS``. Also raised for online carts the buyer
            zeroed, which take the same email confirmation (#1430).
        InvalidZoneSelectionError: 400 if a requested zone is unusable on its tier.
        CheckboxError: A required box is not accepted, or an answer does not fit the current boxes.
    """
    from events.service.batch_ticket_service.context import assert_group_names
    from events.service.batch_ticket_service.eligibility import assert_event_sells_tickets, assert_sale_window

    # RSVP-only first: such an event sells nothing to anyone, logged in or not.
    assert_event_sells_tickets(event)
    # Check if event allows guest access
    if not event.can_attend_without_login:
        raise HttpError(400, str(_("This event requires login to purchase tickets.")))

    # Enforce the holder-name requirement HERE: it needs no user, so it answers before
    # any account is created. create_batch checks it again on the locked rows.
    assert_group_names(event, groups)

    # Enforce the per-tier sale window HERE too, for the same reason: the any-tier
    # TicketSalesGate below passes as long as *some* tier is on sale.
    # Residual: the window can still close between this check and the click (the token
    # lives an hour), and create_batch will then reject the confirmation.
    for group in groups:
        assert_sale_window(group.tier)

    # Guest checkout is unauthenticated: never write billing info into a profile, which
    # could belong to a registered account that merely shares the typed email.
    billing_info = billing_info.model_copy(update={"save_to_profile": False}) if billing_info else None

    # Run the VIES round-trip HERE, before any row lock is taken: claim_invitation_link
    # below locks the EventToken row for the rest of the request (ATOMIC_REQUESTS — the
    # inner atomic() only releases a savepoint), and create_batch takes the tier locks.
    # Neither may be held across a network call (#632). Answerable with no user at all,
    # so it sits with the other user-independent gates. Only the paid-online path needs
    # it; create_batch resolves it itself when handed None.
    from events.service import stripe_service

    buyer_vat_context = None
    if billing_info and any(group.tier.payment_method == models.TicketTier.PaymentMethod.ONLINE for group in groups):
        buyer_vat_context = stripe_service.resolve_attendee_vat_for_reserve(billing_info=billing_info)

    return _check_out_as_guest(
        event,
        groups,
        email,
        first_name,
        last_name,
        discount_code=discount_code,
        billing_info=billing_info,
        buyer_vat_context=buyer_vat_context,
        guest_session=guest_session,
        event_token=event_token,
        attribution=attribution,
        checkbox_answers=checkbox_answers,
    )


@transaction.atomic
def _check_out_as_guest(
    event: models.Event,
    groups: "list[CartGroup]",
    email: str,
    first_name: str,
    last_name: str,
    *,
    discount_code: str | None,
    billing_info: "schema.BuyerBillingInfoSchema | None",
    buyer_vat_context: "BuyerVATContext | None",
    guest_session: str | None,
    event_token: models.EventToken | None,
    attribution: "TicketAttribution | None",
    checkbox_answers: list[CheckboxAnswerInput] | None,
) -> schema.GuestCheckoutResponseSchema:
    """The part of :func:`handle_guest_ticket_checkout` that needs the guest account.

    Its own atomic block: an ``HttpError`` becomes a response inside the view, so the request transaction
    commits. The block rolls back, and a refused checkout keeps no guest, no invitation and no link use.

    Args, returns and raises: see :func:`handle_guest_ticket_checkout`.
    """
    from events.service import discount_code_service
    from events.service.batch_ticket_service import BatchTicketService
    from events.service.batch_ticket_service.context import validate_cart_shape
    from events.service.batch_ticket_service.eligibility import assert_cart_purchasable_by
    from events.service.seating.pick import resolve_requested_zone

    # Create or update guest user. Must come AFTER the gates above (#846 review
    # fix): all are answerable with no user at all, and creating a row / touching
    # the "does an account exist" check before them turns a login-required event
    # into an account-creation side channel / existence oracle.
    user = get_or_create_guest_user(email, first_name, last_name)
    claim_invitation_link(user, event, event_token)

    # Check eligibility (before validating PWYC/discount to prevent information leakage)
    manager = EventManager(user, event)
    manager.check_eligibility(raise_on_false=True)

    # Enforce each tier's purchasable_by rule HERE, so it answers before the discount
    # code is validated. Must run AFTER get_or_create_guest_user: a pending
    # email invitation becomes this user's EventInvitation on row creation.
    assert_cart_purchasable_by(event, user, (group.tier for group in groups))

    # Cart-shape validation (duplicate tier, uniform currency/payment method, PWYC
    # required-iff-PWYC and in bounds, no seat twice) — the single authority shared
    # with BatchTicketService (#846 review fix; see validate_cart_shape's docstring).
    # Checked here too, not only inside create_batch: the discount check below needs a
    # well-formed cart.
    validate_cart_shape(groups)

    # Validate the discount code if provided — AFTER eligibility, mirroring the
    # pre-#846 single-tier handler's order. Cart-aware even for a one-group cart,
    # via the same helper backing the authenticated multi-tier endpoint (#846): a
    # code need not apply to every group, only some. As for the ticket limits in create_batch, a cart that is
    # not online is checked on its own; the confirmation counts the earlier uses of the address.
    dc, valid_tier_ids = None, None
    if discount_code:
        is_online = groups[0].tier.payment_method == models.TicketTier.PaymentMethod.ONLINE
        dc, valid_tier_ids = discount_code_service.validate_cart_discount(
            discount_code, event, groups, user, count_held=is_online
        )

    # Validate the requested zone per group before any tier or seat is locked.
    for group in groups:
        resolve_requested_zone(group.tier, group.price_category_id)

    # Every payment method runs create_batch (Stripe vouches for a paid online cart). Its checks run under the locks:
    # limits, capacity, seats and price. The tickets are stamped ``unconfirmed_guest`` (#1430): a paid guest checkout
    # never proved the email. A cart with no Stripe payment to vouch for them (free, offline, at the door, or an online
    # one that the buyer zeroes with a 100% code, or PWYC plus a code) makes create_batch signal it BEFORE it writes a
    # ticket. Its block rolls back, seat holds included, and the cart takes the email confirmation.
    service = BatchTicketService(
        event,
        user=user,
        groups=groups,
        discount_code=dc,
        discount_valid_tier_ids=valid_tier_ids,
        guest_session=guest_session,
        attribution=attribution,
        unconfirmed_guest=True,
        checkbox_answers=checkbox_answers,
    )
    try:
        result = service.create_batch(billing_info=billing_info, buyer_vat_context=buyer_vat_context)
    except GuestEmailConfirmationRequired as signal:
        return _email_confirmation_response(
            user,
            event,
            groups,
            discount_code=discount_code,
            guest_session=guest_session,
            attribution=attribution,
            # Checked under the locks that the rollback freed: do not read the boxes again.
            checkbox_answers=signal.checkbox_answers,
        )

    # With unconfirmed_guest, create_batch returns only the reservation tuple (every other cart raises
    # above); the narrowing keeps that explicit instead of leaving a dead list branch (#740).
    # ponytail: create_batch's dual return type is what invites this at every call site; a single
    # result object carrying an optional reservation_id would make it unrepresentable (~104 call
    # sites, mostly tests — see #740).
    if not isinstance(result, tuple):
        raise TypeError("an unconfirmed guest's cart must reserve or signal, never issue tickets")
    _tickets, reservation_id = result
    return schema.GuestCheckoutResponseSchema(
        message=None,
        checkout_url=None,
        tickets=[],
        reservation_id=reservation_id,
        requires_payment=True,
    )


def _email_confirmation_response(
    user: RevelUser,
    event: models.Event,
    groups: list["CartGroup"],
    *,
    discount_code: str | None,
    guest_session: str | None,
    attribution: "TicketAttribution | None",
    checkbox_answers: list[CheckboxAnswer],
) -> schema.GuestCheckoutResponseSchema:
    """Park a guest cart behind the emailed confirmation link and say so.

    Stores the cart in a JWT and queues the email on commit; no ticket, payment or code use exists
    until :func:`confirm_guest_action` runs. Used for a cart that is not online and for an
    ONLINE cart the buyer zeroed (#1430).

    Args:
        user: The guest account.
        event: The event.
        groups: The validated cart.
        discount_code: The code string typed by the buyer, re-validated at confirmation.
        guest_session: Guest-hold session id, carried in the token.
        attribution: Sanitised campaign tags, carried in the token.
        checkbox_answers: The checked entries of the cart: ticks in the token, texts in ``CheckboxText``.

    Returns:
        The "check your email" response (no tickets, no payment).

    Raises:
        GuestCartTooLargeError: If the token would exceed ``_GUEST_TOKEN_MAX_CHARS``.
    """
    from events.tasks import send_guest_ticket_confirmation

    token = create_guest_ticket_token(
        user,
        event.id,
        groups=groups,
        discount_code=discount_code,
        guest_session=guest_session,
        attribution=attribution,
        checkbox_answers=checkbox_answers,
    )
    # A multi-tier cart is serialized WHOLE into this token (every group, every
    # item's guest_name and seat_id), so a wide cart with long holder names mints
    # a JWT of tens of KB. The confirmation link carries it as a query parameter,
    # and mail clients, link scanners and proxies truncate long URLs — the buyer
    # would get a 200 here and a dead link in their inbox, with no ticket and no
    # way back. Refuse up front instead. The ceiling is the token alone; the rest
    # of the URL (frontend origin + path) is comfortably inside the ~8 KB that the
    # most restrictive mainstream handlers accept.
    # ponytail: the real fix is to persist the cart and put an opaque handle in the
    # link (as the ONLINE branch's reservation_id already does) — see #632.
    if len(token) > _GUEST_TOKEN_MAX_CHARS:
        raise GuestCartTooLargeError()
    guest_checkbox_service.store_shown_texts(checkbox_answers)

    # The email renders in the guest's stored language, so the group label must use it too (#1770).
    with translation.override(user.language or None):
        tier_name = _cart_tier_name_summary(groups)
    transaction.on_commit(lambda: send_guest_ticket_confirmation.delay(user.email, token, event.name, tier_name))
    return schema.GuestCheckoutResponseSchema(
        message=str(_("Please check your email to confirm your ticket purchase")),
        checkout_url=None,
        tickets=[],
    )


@transaction.atomic
def confirm_guest_action(
    token: str, guest_session: str | None = None
) -> schema.EventRSVPSchema | schema.BatchCheckoutResponse:
    """Confirm a guest action (RSVP or ticket purchase) via JWT token.

    Uses Pydantic's discriminated union to properly decode the token type.

    Args:
        token: JWT token string
        guest_session: Resolved guest-hold session id of the confirming browser,
            so the guest's own seat holds are consumed rather than blocking them

    Returns:
        Created RSVP or BatchCheckoutResponse with ticket(s)

    Raises:
        HttpError: If token is invalid, expired, already used, or eligibility checks fail
        CheckboxRequiredError: A token from before the checkboxes, and a box is now required.
    """
    from events.service.batch_ticket_service import BatchTicketService, CartGroup

    # Decode token using discriminated union
    payload = validate_and_decode_guest_token(token)

    # Get user
    user = get_object_or_404(RevelUser, id=payload.user_id, is_active=True)

    if isinstance(payload, schema.GuestRSVPJWTPayloadSchema):
        # Handle RSVP confirmation
        event = get_object_or_404(models.Event, id=payload.event_id)

        # Re-check eligibility (event state may have changed)
        manager = EventManager(user, event)

        # Convert string literal back to Status enum
        answer_enum = models.EventRSVP.RsvpStatus(payload.answer)

        # Drop the note (never fail the confirmation) if the organizer
        # disabled notes between email-send and link-click.
        note = payload.note if event.accept_rsvp_notes else ""
        confirmed = guest_checkbox_service.confirmed_answers(payload)
        rsvp = manager.rsvp(answer_enum, note=note, confirmed_answers=confirmed)

        # Burn the token; refuses the loser of two concurrent confirmations (rolls the RSVP back)
        consume_one_shot_token(token)

        return schema.EventRSVPSchema.from_orm(rsvp)

    elif isinstance(payload, schema.GuestTicketJWTPayloadSchema):
        # Handle ticket confirmation
        from events.service import discount_code_service

        event = get_object_or_404(models.Event, id=payload.event_id)

        # Normalize both token generations into one shape (#846): a v2 (grouped)
        # token carries `groups` directly; a v1 (flat) token — every one minted
        # before this deploy, plus one built by create_guest_ticket_token's
        # single-tier form — synthesizes a single group from its top-level fields,
        # preserving the legacy "no tickets list" fallback to the user's own name.
        if payload.groups:
            raw_groups = payload.groups
        else:
            if payload.tier_id is None:
                # Every legacy (v1) token was minted with a tier_id; a payload with
                # neither `groups` nor `tier_id` is not a shape this schema allows to
                # exist, but mypy can't see that across the discriminated union.
                raise HttpError(400, str(_("Invalid token payload.")))
            raw_groups = [
                schema.GuestCheckoutGroupPayload(
                    tier_id=payload.tier_id,
                    tickets=payload.tickets or [schema.GuestTicketItemPayload(guest_name=user.get_display_name())],
                    pwyc_amount=payload.pwyc_amount,
                    price_category_id=payload.price_category_id,
                    accessible_required=payload.accessible_required,
                )
            ]

        tiers = {
            raw_group.tier_id: get_object_or_404(models.TicketTier, id=raw_group.tier_id, event=event)
            for raw_group in raw_groups
        }

        # Re-check eligibility (event state may have changed)
        manager = EventManager(user, event)
        manager.check_eligibility(raise_on_false=True)

        # Back to TicketPurchaseItem, once per group, for the discount re-check and the cart. Persons that are
        # gone (#2072) refuse here, before any ticket, place, payment or use of the token.
        items_by_tier = person_store.load(payload.persons_key, raw_groups)

        groups = [
            CartGroup(
                tier=tiers[raw_group.tier_id],
                items=items_by_tier[raw_group.tier_id],
                pwyc_amount=raw_group.pwyc_amount,
                price_category_id=raw_group.price_category_id,
                accessible_required=raw_group.accessible_required,
            )
            for raw_group in raw_groups
        ]

        # Re-validate the discount code if one was stored in the token, exactly like
        # the multi-tier checkout endpoint (#846): only the groups it actually
        # applies to get it, so a code scoped to one tier cannot leak a discount
        # onto the rest of a multi-tier cart.
        dc, valid_tier_ids = None, None
        if payload.discount_code:
            dc, valid_tier_ids = discount_code_service.validate_cart_discount(
                payload.discount_code, event, groups, user
            )

        # Use BatchTicketService for proper seat handling. Deliberately NOT ``unconfirmed_guest``: reaching
        # this point means the buyer clicked the emailed link, which IS the email confirmation (#1430).
        service = BatchTicketService(
            event,
            user=user,
            groups=groups,
            discount_code=dc,
            discount_valid_tier_ids=valid_tier_ids,
            # Prefer the hold-owner session captured in the token so the buyer's own
            # holds are consumed even when confirming from a different device; fall
            # back to the confirming request's cookie for legacy tokens (None).
            guest_session=payload.guest_session or guest_session,
            attribution=payload.attribution,
            # The answers of the request. None (an old token) checks the current boxes with no answers.
            confirmed_answers=guest_checkbox_service.confirmed_answers(payload, tiers, raw_groups),
        )
        result = service.create_batch()

        # Burn the token only after a successful creation (a failed confirm above leaves it usable); the
        # loser of two concurrent clicks is refused here and the surrounding atomic rolls its tickets back.
        consume_one_shot_token(token)
        transaction.on_commit(lambda: person_store.discard(payload.persons_key), robust=True)

        # Branch on the returned SHAPE, as at the first call site (#740). The token
        # is only minted for non-online tiers, but the tier can be flipped to ONLINE
        # between the email being sent and the buyer clicking it — then create_batch
        # reserves and returns (tickets, reservation_id), and the buyer must get the
        # reservation handle rather than a 500 for work already committed.
        if isinstance(result, tuple):
            _tickets, reservation_id = result
            return schema.BatchCheckoutResponse(
                checkout_url=None,
                tickets=[],
                reservation_id=reservation_id,
                requires_payment=True,
            )

        return schema.BatchCheckoutResponse(
            checkout_url=None,
            tickets=[schema.UserTicketSchema.from_orm(t) for t in result if not t.is_group_companion],
        )

    # This should never happen with proper discriminated union, but satisfy mypy
    raise HttpError(400, str(_("Invalid token type")))
