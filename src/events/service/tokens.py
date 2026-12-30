"""Event token management for invitations and access control."""

import typing as t
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.utils import get_or_create_with_race_protection
from events.models import Event, EventInvitation, EventToken, TicketTier
from events.schema import EventTokenUpdateSchema
from events.service.holder_visibility import is_known_holder_id
from events.utils import get_invitation_message
from events.utils.visibility import is_shut_out

TOKEN_GONE_MESSAGES = {
    "expired": _("This invitation link has expired."),
    "used_up": _("This invitation link has reached its maximum number of uses."),
}


def foreign_tier_ids(event_id: UUID, tier_ids: t.Iterable[UUID]) -> list[UUID]:
    """Return the tier IDs that do not belong to the event, in input order.

    Args:
        event_id: The ID of the event the tiers must belong to.
        tier_ids: The tier IDs to check.

    Returns:
        The IDs that are not tiers of the event (unknown IDs included).
    """
    unique_ids = list(dict.fromkeys(tier_ids))
    if not unique_ids:
        return []
    owned = set(TicketTier.objects.filter(pk__in=unique_ids, event_id=event_id).values_list("pk", flat=True))
    return [tid for tid in unique_ids if tid not in owned]


def _validate_tier_ownership(event: Event, tier_ids: t.Sequence[UUID]) -> list[TicketTier]:
    """Validate that all provided tier IDs belong to the given event.

    Args:
        event: The event the tiers must belong to.
        tier_ids: The tier IDs to validate.

    Returns:
        The list of resolved TicketTier instances (de-duplicated, order not preserved).

    Raises:
        HttpError 404: If any tier ID does not belong to the event.
    """
    unique_ids = list(dict.fromkeys(tier_ids))
    if not unique_ids:
        return []
    missing = [str(tid) for tid in foreign_tier_ids(event.pk, unique_ids)]
    if missing:
        # Raised as HttpError (not a bare ``TicketTier.DoesNotExist``) so the two
        # token controllers no longer need a try/except to translate it — the 404
        # and its message are exactly what they already produced. Note this keeps
        # ninja's ``HttpError``, *not* Django's ``Http404``: the latter routes
        # through ``make_static_handler(404, "Not found.")`` and would discard the
        # offending ids the organizer needs.
        raise HttpError(404, str(_("Ticket tiers not found: %(ids)s")) % {"ids": ", ".join(missing)})
    return list(TicketTier.objects.filter(pk__in=unique_ids, event=event))


def create_event_token(
    *,
    event: Event,
    issuer: RevelUser,
    duration: timedelta | int = 60,
    invitation_payload: dict[str, t.Any] | None = None,
    ticket_tier_ids: list[UUID] | None = None,
    name: str | None = None,
    grants_invitation: bool = False,
    max_uses: int = 0,
) -> EventToken:
    """Create a temporary event token.

    Args:
        event: The event this token is for.
        issuer: The user creating the token.
        duration: Token validity duration (timedelta or minutes as int).
        invitation_payload: Additional data to include in invitations claimed with this token.
        ticket_tier_ids: Optional ticket tier IDs to associate with invitations.
        name: Optional name/label for the token.
        grants_invitation: Whether claiming this token grants an invitation.
        max_uses: Maximum number of times this token can be used (0 = unlimited).

    Returns:
        The created EventToken.
    """
    if isinstance(duration, int):
        duration = timedelta(minutes=duration)
    expires_at = timezone.now() + duration if duration else None
    token = EventToken.objects.create(
        name=name,
        issuer=issuer,
        event=event,
        expires_at=expires_at,
        max_uses=max_uses,
        grants_invitation=grants_invitation,
        invitation_payload=invitation_payload,
    )
    if ticket_tier_ids:
        tiers = _validate_tier_ownership(event, ticket_tier_ids)
        token.ticket_tiers.set(tiers)
    # Refetch with prefetch to ensure M2M is loaded for serialization
    return EventToken.objects.select_related("event").prefetch_related("ticket_tiers").get(pk=token.pk)


@transaction.atomic
def update_event_token(token: EventToken, payload: EventTokenUpdateSchema) -> EventToken:
    """Update an existing event token's configuration.

    Validates tier ownership against the token's event, applies scalar updates
    via a targeted ``.objects.filter(pk=...).update(...)`` (deliberately avoiding
    ``instance.save()`` so as not to overwrite concurrent ``uses`` increments
    happening in ``claim_invitation``), and replaces the M2M tier set when
    ``ticket_tier_ids`` is provided in the payload. The scalar update and
    the M2M replacement are wrapped in a single transaction so a failure
    in either leaves the token unchanged.

    Args:
        token: The EventToken to update.
        payload: Partial update payload. Fields not set in the payload are
            preserved. ``ticket_tier_ids`` is an M2M replacement when present.

    Returns:
        The updated EventToken with ``ticket_tiers`` prefetched for serialization.

    Raises:
        HttpError 404: If any tier ID in the payload does not belong to the
            token's event.
    """
    payload_dict = payload.model_dump(exclude_unset=True)
    tier_ids = payload_dict.pop("ticket_tier_ids", None)
    tiers = _validate_tier_ownership(token.event, tier_ids) if tier_ids is not None else None

    # Update scalar fields via targeted .update() to avoid overwriting
    # concurrent `uses` changes happening in claim_invitation.
    if payload_dict:
        EventToken.objects.filter(pk=token.pk).update(**payload_dict)

    if tiers is not None:
        token.ticket_tiers.set(tiers)

    return EventToken.objects.select_related("event").prefetch_related("ticket_tiers").get(pk=token.pk)


class TokenRejection(t.NamedTuple):
    """Why a token was rejected, plus the event it belongs to."""

    reason: t.Literal["expired", "used_up"]
    event_id: UUID


def get_event_token(token: str) -> EventToken | None:
    """Retrieve an EventToken by its ID.

    Returns the token only if it is still valid: not expired and not
    exhausted (``uses < max_uses``, or ``max_uses == 0`` for unlimited).

    Args:
        token: The token ID string.

    Returns:
        The EventToken if found and still valid, None otherwise.
    """
    return (
        EventToken.objects.select_related("event", "event__organization")
        .prefetch_related("ticket_tiers")
        .filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
            Q(max_uses=0) | Q(uses__lt=F("max_uses")),
            pk=token,
        )
        .first()
    )


def get_token_rejection_reason(token: str) -> TokenRejection | None:
    """Diagnose why a token is no longer valid.

    Called only after get_event_token() returned None to distinguish
    "token doesn't exist" from "token expired / used up".

    Returns:
        TokenRejection with the reason and event_id, or None if the token
        simply doesn't exist (genuine 404).
    """
    event_token = EventToken.objects.only("expires_at", "uses", "max_uses", "event_id").filter(pk=token).first()
    if event_token is None:
        return None
    if event_token.expires_at and event_token.expires_at <= timezone.now():
        return TokenRejection(reason="expired", event_id=event_token.event_id)
    if event_token.max_uses and event_token.uses >= event_token.max_uses:
        return TokenRejection(reason="used_up", event_id=event_token.event_id)
    return None


INVITATION_WAIVER_FIELDS = (
    "waives_questionnaire",
    "waives_purchase",
    "overrides_max_attendees",
    "waives_membership_required",
    "waives_rsvp_deadline",
    "waives_apply_deadline",
)


def _default_greeting(user: RevelUser, organization_id: UUID) -> str:
    """Display name for a known holder of the organization, else the email."""
    return user.get_display_name() if is_known_holder_id(organization_id, user.pk) else user.email


@transaction.atomic
def claim_invitation(user: RevelUser, token: str, greeting: str | None = None) -> EventInvitation | None:
    """Claim an invitation using an event token.

    Args:
        user: The user claiming the invitation.
        token: The token ID to claim.
        greeting: Name used in the default invitation message. Defaults to the account's display name when the
            organization knows the account through its own acts, else its email, so staff never see a name the
            organization was not given. The anonymous guest path passes the email explicitly.

    A claim on an existing invitation turns on the waivers the token grants (never off) and adds its tiers.
    Each claim that creates an invitation, turns on a waiver or adds a tier uses up one token use; a repeat
    claim that changes nothing returns the existing invitation unchanged, also when the token is used up.

    Returns:
        The EventInvitation (new, updated or unchanged), or None if the token is invalid, does not grant
        invitations, or has reached max uses for a claim that would grant something, or if the user is banned or
        hard-blacklisted in the organization (no use is spent).
    """
    # Lock the token row (only that row) so concurrent claims cannot exceed max_uses.
    event_token = (
        EventToken.objects.select_for_update(of=("self",))
        .select_related("event__organization")
        .prefetch_related("ticket_tiers")
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()), pk=token)
        .first()
    )
    if event_token is None:
        return None
    if not event_token.grants_invitation:
        return None
    if is_shut_out(user, event_token.event.organization):
        return None
    used_up = bool(event_token.max_uses) and event_token.uses >= event_token.max_uses
    # A waiver is granted only by a literal True, on the create and the merge path alike.
    payload = {
        key: value
        for key, value in (event_token.invitation_payload or {}).items()
        if key not in INVITATION_WAIVER_FIELDS or value is True
    }
    token_tiers = list(event_token.ticket_tiers.all())

    existing = EventInvitation.objects.select_for_update().filter(event=event_token.event, user=user).first()
    if existing is not None:
        return _merge_into_existing(existing, event_token, payload, token_tiers, used_up)
    if used_up:
        return None
    # Warning: do not save the event_token object directly here; use update() to avoid races.
    defaults = {**payload}
    if not defaults.get("custom_message"):
        defaults["custom_message"] = get_invitation_message(
            greeting or _default_greeting(user, event_token.event.organization_id), event_token.event
        )
    invitation, created = get_or_create_with_race_protection(
        EventInvitation, Q(event=event_token.event, user=user), {**defaults, "event": event_token.event, "user": user}
    )
    if not created:  # another request created it after our lookup
        locked = get_object_or_404(EventInvitation.objects.select_for_update(), pk=invitation.pk)
        return _merge_into_existing(locked, event_token, payload, token_tiers, used_up)
    EventToken.objects.filter(pk=event_token.pk).update(uses=F("uses") + 1)
    if token_tiers:
        invitation.tiers.add(*token_tiers)
    return invitation


def _merge_into_existing(
    invitation: EventInvitation,
    event_token: EventToken,
    payload: dict[str, t.Any],
    token_tiers: list[TicketTier],
    used_up: bool,
) -> EventInvitation | None:
    """Add the token's waivers and tiers to an invitation the user already holds (caller holds the row locks).

    Turns waivers on, never off. A claim that grants something uses up one token use, and is refused (None) when
    the token is used up. A claim that grants nothing returns the invitation unchanged and uses nothing.
    """
    granted = [f for f in INVITATION_WAIVER_FIELDS if payload.get(f) is True and not getattr(invitation, f)]
    linked = set(invitation.tiers.values_list("pk", flat=True))
    new_tiers = [tier for tier in token_tiers if tier.pk not in linked]
    if not granted and not new_tiers:
        return invitation
    if used_up:
        return None
    if granted:
        for field in granted:
            setattr(invitation, field, True)
        invitation.save(update_fields=[*granted, "updated_at"])
    if new_tiers:
        invitation.tiers.add(*new_tiers)
    EventToken.objects.filter(pk=event_token.pk).update(uses=F("uses") + 1)
    return invitation
