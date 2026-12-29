# src/telegram/keyboards.py


from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardRemove, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from accounts.models import RevelUser
from common.models import SiteSettings
from events.models import Event
from events.service.event_manager import EventUserEligibility, NextStep

# --- Reply Keyboards ---

remove_keyboard = ReplyKeyboardRemove()  # Convenience object

# --- Inline Keyboards ---

# Callback data for status-only buttons; the handler just acknowledges the tap.
PENDING_STATUS_CALLBACK = "pending_status"

_PENDING_MEMBERSHIP_LABELS: dict[NextStep, str] = {
    NextStep.WAIT_FOR_MEMBERSHIP_APPROVAL: "⏳ Membership application pending",
    NextStep.WAIT_FOR_MEMBERSHIP_QUESTIONNAIRE_EVALUATION: "⏳ Membership questionnaire under review",
}


def get_broadcast_confirmation_keyboard() -> InlineKeyboardMarkup:  # NEW
    """Creates an inline keyboard for broadcast confirmation."""
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Yes, Broadcast Now", callback_data="broadcast_confirm:yes")
    builder.button(text="❌ No, Cancel Broadcast", callback_data="broadcast_confirm:no")
    builder.adjust(1)  # Make buttons full width for emphasis
    return builder.as_markup()


def _event_details_builder(event: Event) -> InlineKeyboardBuilder:
    """Start an event keyboard with the "Event details" button."""
    url = f"{SiteSettings.get_solo().frontend_base_url}/events/{event.id}"
    builder = InlineKeyboardBuilder()
    builder.button(text="🎉 Event details", web_app=WebAppInfo(url=url))
    builder.adjust(1, 1)
    return builder


def get_event_place_keyboard(event: Event, *, can_cancel_rsvp: bool) -> InlineKeyboardMarkup:
    """Keyboard for a user who already has a place: details, plus the ways to give up a YES RSVP."""
    builder = _event_details_builder(event)
    if can_cancel_rsvp:
        builder.button(text="❌ Not Going", callback_data=f"rsvp:{event.id}:no")
        builder.button(text="🤔 Maybe", callback_data=f"rsvp:{event.id}:maybe")
        builder.adjust(1, 2)
    return builder.as_markup()


class EventKeyboardHandler:
    def __init__(self, event: Event, eligibility: EventUserEligibility, user: RevelUser) -> None:
        """This class handles the creation of keyboards for a specific event.

        Note: the event must prefetch the ticket_tiers
        """
        self.event = event
        self.user = user
        self.eligibility = eligibility
        self.builder = _event_details_builder(event)

    def get_eligible_keyboard(self) -> InlineKeyboardMarkup:
        """Get the eligible keyboard."""
        if self.eligibility.allowed:
            return self._get_keyboard_allowed()
        return self._get_keyboard_not_allowed()

    def _get_keyboard_allowed(self) -> InlineKeyboardMarkup:
        if self.event.requires_ticket:
            return self._get_keyboard_ticket()
        return self._get_keyboard_rsvp()

    def _get_keyboard_ticket(self) -> InlineKeyboardMarkup:
        # For ticketed events, only show the event details link (already added in __init__)
        # Users should purchase tickets through the frontend
        return self.builder.as_markup()

    def _get_keyboard_rsvp(self) -> InlineKeyboardMarkup:
        self.builder.button(text="✅ Going", callback_data=f"rsvp:{self.event.id}:yes")
        self.builder.button(text="❌ Not Going", callback_data=f"rsvp:{self.event.id}:no")
        self.builder.button(text="🤔 Maybe", callback_data=f"rsvp:{self.event.id}:maybe")
        self.builder.adjust(1, 2, 1)  # Two buttons on the first row, one on the second
        return self.builder.as_markup()

    def _get_keyboard_not_allowed(self) -> InlineKeyboardMarkup:
        # For users who are not eligible, show simple action buttons for common next steps
        # More complex flows (questionnaires, waitlist) should be done via the frontend
        if self.eligibility.next_step == NextStep.REQUEST_INVITATION:
            self.builder.button(
                text="💌 Request Invitation",
                callback_data=f"request_invitation:{self.event.id}",
            )
        elif self.eligibility.next_step == NextStep.BECOME_MEMBER:
            self.builder.button(
                text="👤 Become Member",
                callback_data=f"become_member:{self.event.organization_id}",
            )
        elif self.eligibility.next_step in _PENDING_MEMBERSHIP_LABELS:
            # Non-actionable status line: the user is waiting on the organizers.
            self.builder.button(
                text=_PENDING_MEMBERSHIP_LABELS[self.eligibility.next_step],
                callback_data=PENDING_STATUS_CALLBACK,
            )
        elif self.eligibility.next_step == NextStep.JOIN_WAITLIST:
            self.builder.button(
                text="⌛ Join Waitlist",
                callback_data=f"join_waitlist:{self.event.id}",
            )

        # For all other next steps, users should use the event details link (already added in __init__)
        return self.builder.as_markup()


def get_event_eligible_keyboard(
    event: Event, eligibility: EventUserEligibility, user: RevelUser
) -> InlineKeyboardMarkup:
    """Get the eligible keyboard."""
    handler = EventKeyboardHandler(event, eligibility, user)
    return handler.get_eligible_keyboard()
