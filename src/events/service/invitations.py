"""Invitation request management for events."""

from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Event, EventInvitation, EventInvitationRequest, TicketTier


def is_apply_deadline_passed(event: Event, invitation: EventInvitation | None) -> bool:
    """Return True if the application deadline has passed and the invitation does not waive it.

    The eligibility gate and the questionnaire submit endpoint both use this, so they cannot drift (#1958).
    """
    if timezone.now() <= event.effective_apply_deadline:
        return False
    return not (invitation is not None and invitation.waives_apply_deadline)


def is_apply_deadline_passed_for_user(event: Event, user: RevelUser) -> bool:
    """Like `is_apply_deadline_passed`, loading the user's invitation for the event."""
    invitation = EventInvitation.objects.filter(event=event, user=user).first()
    return is_apply_deadline_passed(event, invitation)


def create_invitation_request(event: Event, user: RevelUser, message: str | None = None) -> EventInvitationRequest:
    """Create an invitation request.

    Args:
        event: The event to request an invitation for.
        user: The user requesting the invitation.
        message: Optional message from the user explaining why they want to attend.

    Returns:
        The created EventInvitationRequest.

    Raises:
        HttpError: If the event does not accept invitation requests, the user is already invited,
                  a request already exists (a rejection is final), or the application deadline has passed.
    """
    if not event.accept_invitation_requests:
        raise HttpError(400, str(_("This event does not accept invitation requests.")))

    if timezone.now() > event.effective_apply_deadline:
        raise HttpError(400, str(_("The application deadline has passed.")))

    if EventInvitation.objects.filter(event=event, user=user).exists():
        raise HttpError(400, str(_("You are already invited to this event.")))

    # One request per person and event (unique constraint), whatever its status.
    existing = EventInvitationRequest.objects.filter(event=event, user=user).first()
    if existing is not None:
        if existing.status == EventInvitationRequest.InvitationRequestStatus.REJECTED:
            raise HttpError(400, str(_("Your invitation request was rejected.")))
        raise HttpError(400, str(_("You have already requested an invitation to this event.")))

    return EventInvitationRequest.objects.create(event=event, user=user, message=message)


@transaction.atomic
def withdraw_invitation_request(request_id: UUID, user: RevelUser) -> None:
    """Delete the user's own invitation request while it is pending.

    An approved request whose invitation staff removed can be deleted too, so the person can ask again.
    A rejection is final.

    Args:
        request_id: The request to withdraw.
        user: The user who made the request.

    Raises:
        Http404: The request does not exist or belongs to someone else.
        HttpError: 400 when the organizer has already decided the request.
    """
    # Locked, so a decision that commits at the same time is seen.
    invitation_request = get_object_or_404(EventInvitationRequest.objects.select_for_update(), pk=request_id, user=user)
    status = EventInvitationRequest.InvitationRequestStatus
    if invitation_request.status == status.REJECTED or (
        invitation_request.status == status.APPROVED
        and EventInvitation.objects.filter(event_id=invitation_request.event_id, user=user).exists()
    ):
        raise HttpError(400, str(_("This invitation request has already been decided.")))
    invitation_request.delete()


@transaction.atomic
def approve_invitation_request(
    invitation_request: EventInvitationRequest,
    decided_by: RevelUser,
    tiers: list[TicketTier] | None = None,
) -> EventInvitationRequest:
    """Approve an invitation request.

    Args:
        invitation_request: The request to approve.
        decided_by: The user approving the request.
        tiers: Optional ticket tiers to assign to the invitation.

    Returns:
        The updated EventInvitationRequest.
    """
    invitation_request.status = EventInvitationRequest.InvitationRequestStatus.APPROVED
    invitation_request.decided_by = decided_by
    invitation_request.save(update_fields=["status", "decided_by"])
    invitation, _ = EventInvitation.objects.get_or_create(event=invitation_request.event, user=invitation_request.user)
    if tiers is not None:
        invitation.tiers.set(tiers)
    return invitation_request


def reject_invitation_request(
    invitation_request: EventInvitationRequest, decided_by: RevelUser
) -> EventInvitationRequest:
    """Reject an invitation request.

    Args:
        invitation_request: The request to reject.
        decided_by: The user rejecting the request.

    Returns:
        The updated EventInvitationRequest.
    """
    invitation_request.status = EventInvitationRequest.InvitationRequestStatus.REJECTED
    invitation_request.decided_by = decided_by
    invitation_request.save(update_fields=["status", "decided_by"])
    return invitation_request
