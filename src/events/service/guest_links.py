"""The invitation link of a guest: the claim at the request, and the claim at the click on the emailed link."""

import typing as t
from uuid import UUID

from django.db import transaction
from django.http import Http404
from ninja.errors import HttpError

from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from events import models
from events.service.tokens import TOKEN_GONE_MESSAGES, claim_invitation, get_event_token, get_token_rejection_reason
from events.utils.visibility import is_shut_out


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
    if event_token is None or event_token.event_id != event.id:
        return
    # claim_invitation locks the token row (select_for_update) — needs a transaction.
    with transaction.atomic():
        # The account row before every other row lock (#1476): the claim locks the token and the guest's
        # invitation, and a deletion of the account locks the account row and then deletes that invitation.
        # A checkout takes the account lock later (create_batch), so it must come first here.
        lock_account_for_checkout(user)
        claim_invitation(user, event_token.pk, greeting=user.email)


def claim_carried_link(
    user: RevelUser, event: models.Event, event_token_id: str | None, tier_ids: t.Collection[UUID] = ()
) -> None:
    """Claim the invitation link that a confirmation token carries (guest questionnaires on, #2118).

    The request only tried the claim and took it back. So a click that is refused, or a guest who has yet to answer
    the questionnaire, does not use up the link. The link may have ended since the request. Then the guest must see
    the event and the tiers without it, as at a request. The same holds for a tier that staff took from the link.

    Args:
        user: The guest account.
        event: The event.
        event_token_id: The link in the confirmation token. None: nothing to do.
        tier_ids: The tiers of the cart.

    Raises:
        HttpError: 410 if the link ended and the guest cannot see the event or a tier without it.
        Http404: As above, for a link that is gone.
    """
    if not event_token_id:
        return
    rejection = get_token_rejection_reason(event_token_id)  # before the claim, which can take the last use
    claim_invitation_link(user, event, models.EventToken.objects.filter(pk=event_token_id).first())
    if is_shut_out(user, event.organization):
        return  # the eligibility check refuses with the reason
    link = get_event_token(event_token_id)
    allowed_ids = [event.pk] if link is not None and link.event_id == event.pk else None
    visible = models.Event.objects.for_user(user, include_past=True, allowed_ids=allowed_ids)
    seen_tiers = models.TicketTier.objects.for_visible_event(event, user).filter(pk__in=tier_ids)
    if visible.filter(pk=event.pk).exists() and set(tier_ids) <= set(seen_tiers.values_list("pk", flat=True)):
        return
    if rejection is None:
        raise Http404()
    raise HttpError(410, str(TOKEN_GONE_MESSAGES[rejection.reason]))
