# src/telegram/routers/events.py

import typing as t
import uuid
from html import escape

import structlog
from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from asgiref.sync import sync_to_async

from accounts.models import RevelUser
from common.exception_logging import error_summary, traceback_without_text
from events.exceptions import CheckboxError
from events.models import (
    Event,
    EventInvitationRequest,
    EventWaitList,
    Organization,
    WhitelistRequest,
)
from events.service import event_service, organization_service, whitelist_service
from events.service.event_manager import EligibilityService, EventManager, NextStep, UserIsIneligibleError
from events.service.membership_manager import MembershipApplicationIneligibleError
from events.service.waitlist_service import enqueue_waitlist_processing
from events.utils.attendance import has_place
from events.utils.frontend_urls import frontend_base_url_for
from telegram.keyboards import PENDING_STATUS_CALLBACK, get_event_eligible_keyboard
from telegram.middleware import AuthorizationMiddleware
from telegram.models import TelegramUser

logger = structlog.get_logger(__name__)
router = Router(name="events-router")

# Register middleware at router level to access handler flags
router.message.middleware(AuthorizationMiddleware())
router.callback_query.middleware(AuthorizationMiddleware())


@sync_to_async
def get_ticket_handler(user: RevelUser, event: Event) -> EventManager:
    """Helper function to get TicketHandler async."""
    return EventManager(user, event)


@router.callback_query(F.data.startswith("rsvp:"), flags={"requires_linked_user": True})
async def cb_handle_rsvp(callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser) -> None:
    """Handles RSVP callback queries."""
    assert callback.data is not None
    assert isinstance(callback.message, Message)

    _, event_id_str, status = callback.data.split(":")
    event_id = uuid.UUID(event_id_str)
    # Resolve within the user's visibility scope (see cb_handle_join_waitlist). include_past
    # keeps RSVPs to events that already started working as before.
    try:
        event = await sync_to_async(lambda: Event.objects.for_user(user, include_past=True).get(id=event_id))()
    except Event.DoesNotExist:
        await callback.message.answer("❌ This event is not available.", parse_mode="HTML")
        await callback.answer()
        return

    handler = await get_ticket_handler(user, event)

    try:
        await sync_to_async(handler.rsvp)(status)  # type: ignore[arg-type]
    except UserIsIneligibleError as e:
        logger.warning(
            "user_ineligible_for_rsvp",
            user_id=str(user.id),
            event_id=str(event.id),
            reason=e.eligibility.reason,
            next_step=e.eligibility.next_step,
        )

        # Handle JOIN_WAITLIST case with appropriate keyboard
        if e.eligibility.next_step == NextStep.JOIN_WAITLIST:
            keyboard = await sync_to_async(get_event_eligible_keyboard)(event, e.eligibility, user)
            await callback.message.answer(
                f"⌛ Sorry, <b>{escape(event.name)}</b> is currently full.\n\n"
                f"{e.eligibility.reason}\n\n"
                f"You can join the waitlist to be notified when spots become available.",
                reply_markup=keyboard,
                parse_mode="HTML",
            )
            await callback.answer()
            return

        # For other ineligibility cases, show a generic message
        await callback.message.answer(
            f"❌ Sorry, you are not eligible to RSVP for <b>{escape(event.name)}</b>.\n\n"
            f"Reason: {e.eligibility.reason}",
            parse_mode="HTML",
        )
        await callback.answer()
        return
    except CheckboxError:
        # The bot cannot show the checkboxes of the event (#2071): only a "yes" gets here.
        # The platform origin, as for the links of the keyboards.
        url = f"{await sync_to_async(frontend_base_url_for)(None)}/events/{event.id}"
        await callback.message.answer(
            f"☑️ <b>{escape(event.name)}</b> asks you to accept something before you say yes.\n\n"
            f'Please <a href="{escape(url)}">RSVP on the event page</a>.',
            parse_mode="HTML",
        )
        await callback.answer()
        return

    # Only send success message if RSVP actually succeeded
    await callback.message.answer(_get_rsvp_response_text(status).format(escape(event.name)))  # type: ignore[arg-type]
    await callback.answer()


def _get_rsvp_response_text(rsvp: t.Literal["yes", "no", "maybe"]) -> str:
    match rsvp:
        case "yes":
            return 'Thank you for confirming your presence to "{}". See you there 🎉'
        case "no":
            return "No hard feelings ✌️"
        case "maybe":
            return "No worries, let us know at a later time 😌"
    raise ValueError(f"Invalid rsvp: {rsvp}")


@router.callback_query(F.data.startswith("request_invitation:"), flags={"requires_linked_user": True})
async def cb_handle_request_invitation(callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser) -> None:
    """Handles the 'Request Invitation' button press."""
    assert callback.data is not None
    assert isinstance(callback.message, Message)
    _, event_id_str = callback.data.split(":")
    event_id = uuid.UUID(event_id_str)
    try:
        event = await sync_to_async(
            lambda: Event.objects.for_user(user, include_past=True).select_related("organization").get(id=event_id)
        )()
    except Event.DoesNotExist:
        await callback.message.answer("❌ This event is not available.", parse_mode="HTML")
        await callback.answer()
        return

    try:
        await sync_to_async(event_service.create_invitation_request)(event=event, user=user, message=None)
        await callback.message.answer(
            f"✅ Your invitation request for <b>{escape(event.name)}</b> has been sent to the organizers. "
            f"You'll be notified when they respond."
        )
    except Exception as e:
        logger.error(
            "failed_to_create_invitation_request",
            event_id=str(event.id),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.message.answer("❌ Sorry, something went wrong. Please try again later.")


@router.callback_query(F.data.startswith("become_member:"), flags={"requires_linked_user": True})
async def cb_handle_become_member(callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser) -> None:
    """Handles the 'Request Membership' button press."""
    assert callback.data is not None
    assert isinstance(callback.message, Message)
    _, org_id_str = callback.data.split(":")
    org_id = uuid.UUID(org_id_str)

    try:
        organization = await sync_to_async(lambda: Organization.objects.for_user(user).get(id=org_id))()
    except Organization.DoesNotExist:
        await callback.message.answer("❌ This organization is not available.", parse_mode="HTML")
        await callback.answer()
        return

    try:
        await sync_to_async(organization_service.create_membership_request)(
            organization=organization, user=user, message=None
        )
        await callback.message.answer(
            f"✅ Your membership request for <b>{escape(organization.name)}</b> has been sent to the organizers. "
            f"You'll be notified when they respond."
        )
    except MembershipApplicationIneligibleError:
        await callback.message.answer(
            "❌ This organization requires a complete profile (profile picture, pronouns and name). "
            "Complete your profile on Revel, then try again."
        )
    except Exception as e:
        logger.error(
            "failed_to_create_membership_request",
            org_id=str(org_id),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.message.answer("❌ Sorry, something went wrong. Please try again later.")


@router.callback_query(F.data == PENDING_STATUS_CALLBACK)
async def cb_handle_pending_status(callback: CallbackQuery) -> None:
    """Acknowledge a tap on a status-only button (nothing to do but wait)."""
    await callback.answer("Nothing to do yet — the organizers will get back to you.")


@router.callback_query(F.data.startswith("join_waitlist:"), flags={"requires_linked_user": True})
async def cb_handle_join_waitlist(callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser) -> None:
    """Handles the 'Join Waitlist' button press."""
    assert callback.data is not None
    assert isinstance(callback.message, Message)
    _, event_id_str = callback.data.split(":")
    event_id = uuid.UUID(event_id_str)

    try:
        # Resolve within the user's visibility scope so the bot never acts on (or reveals)
        # an event the user cannot see — mirrors the HTTP endpoint's get_one(). for_user()
        # runs synchronous ORM queries while building the queryset, so it must run via
        # sync_to_async rather than being awaited as a lazy queryset.
        try:
            event = await sync_to_async(lambda: Event.objects.for_user(user).get(id=event_id))()
        except Event.DoesNotExist:
            await callback.message.answer("❌ This event is not available.", parse_mode="HTML")
            await callback.answer()
            return

        if not event.waitlist_open:
            await callback.message.answer(
                f"❌ The waitlist for <b>{escape(event.name)}</b> is not currently open.",
                parse_mode="HTML",
            )
            await callback.answer()
            return

        # Idempotency: already on the waitlist.
        if await EventWaitList.objects.filter(event=event, user=user).aexists():
            await callback.message.answer(
                f"ℹ️ You are already on the waitlist for <b>{escape(event.name)}</b>!", parse_mode="HTML"
            )
            await callback.answer()
            return

        # Run the full eligibility pipeline and only join when capacity is the *sole* obstacle,
        # exactly like the HTTP /waitlist/join endpoint. Without this, an ineligible user could
        # join the waitlist and squat scarce capacity via PENDING offers (and waitlist invisible
        # events), since waitlist selection trusts membership without re-checking eligibility.
        eligibility = await sync_to_async(lambda: EligibilityService(user, event).check_eligibility())()
        waitlist_next_steps = {NextStep.JOIN_WAITLIST, NextStep.WAIT_FOR_OPEN_SPOT}
        # A gate that blocks the user (a ban, for example) answers first, below.
        if (eligibility.allowed or eligibility.next_step in waitlist_next_steps) and await sync_to_async(has_place)(
            event.id, user.id
        ):
            await callback.message.answer(
                f"ℹ️ You are already attending <b>{escape(event.name)}</b>!", parse_mode="HTML"
            )
            await callback.answer()
            return

        if eligibility.allowed:
            await callback.message.answer(
                f"✅ <b>{escape(event.name)}</b> has spots available — you can register directly!",
                parse_mode="HTML",
            )
            await callback.answer()
            return

        if eligibility.next_step not in waitlist_next_steps:
            await callback.message.answer(
                f"❌ Sorry, you are not eligible to join the waitlist for <b>{escape(event.name)}</b>.\n\n"
                f"Reason: {eligibility.reason}",
                parse_mode="HTML",
            )
            await callback.answer()
            return

        _, created = await EventWaitList.objects.aget_or_create(event=event, user=user)
        await sync_to_async(enqueue_waitlist_processing)(event.id)

        if created:
            await callback.message.answer(
                f"✅ You are on the waitlist for <b>{escape(event.name)}</b>!", parse_mode="HTML"
            )
        else:
            await callback.message.answer(
                f"ℹ️ You are already on the waitlist for <b>{escape(event.name)}</b>!", parse_mode="HTML"
            )
        await callback.answer()
    except Exception as e:
        logger.error(
            "failed_to_join_waitlist",
            event_id=str(event_id),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.message.answer("❌ Sorry, something went wrong. Please try again later.")
        await callback.answer()


@router.callback_query(
    F.data.startswith("invitation_request_accept:"),
    flags={
        "requires_linked_user": True,
        "staff_permission": "invite_to_event",
        "permission_entity": "invitation_request",
    },
)
async def cb_handle_invitation_request_accept(
    callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser, checked_entity: EventInvitationRequest
) -> None:
    """Handles accepting an invitation request (organizer action)."""
    assert isinstance(callback.message, Message)

    try:
        await sync_to_async(event_service.approve_invitation_request)(checked_entity, decided_by=user)
        await callback.message.edit_text(
            f"✅ Invitation request from <b>{escape(checked_entity.user.get_display_name())}</b> "
            f"for <b>{escape(checked_entity.event.name)}</b> has been <b>accepted</b>.",
            reply_markup=None,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(
            "failed_to_accept_invitation_request",
            request_id=str(checked_entity.pk),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.answer("❌ Sorry, something went wrong. Please try again later.", show_alert=True)


@router.callback_query(
    F.data.startswith("invitation_request_reject:"),
    flags={
        "requires_linked_user": True,
        "staff_permission": "invite_to_event",
        "permission_entity": "invitation_request",
    },
)
async def cb_handle_invitation_request_reject(
    callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser, checked_entity: EventInvitationRequest
) -> None:
    """Handles rejecting an invitation request (organizer action)."""
    assert isinstance(callback.message, Message)

    try:
        await sync_to_async(event_service.reject_invitation_request)(checked_entity, decided_by=user)
        await callback.message.edit_text(
            f"❌ Invitation request from <b>{escape(checked_entity.user.get_display_name())}</b> "
            f"for <b>{escape(checked_entity.event.name)}</b> has been <b>rejected</b>.",
            reply_markup=None,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(
            "failed_to_reject_invitation_request",
            request_id=str(checked_entity.pk),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.answer("❌ Sorry, something went wrong. Please try again later.", show_alert=True)


@router.callback_query(
    F.data.startswith("whitelist_request_approve:"),
    flags={
        "requires_linked_user": True,
        "staff_permission": "manage_members",
        "permission_entity": "whitelist_request",
    },
)
async def cb_handle_whitelist_request_approve(
    callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser, checked_entity: WhitelistRequest
) -> None:
    """Handles approving a whitelist request (organizer action)."""
    assert isinstance(callback.message, Message)

    try:
        await sync_to_async(whitelist_service.approve_whitelist_request)(checked_entity, decided_by=user)
        await callback.message.edit_text(
            f"✅ Whitelist request from <b>{escape(checked_entity.user.get_display_name())}</b> "
            f"for <b>{escape(checked_entity.organization.name)}</b> has been <b>approved</b>.",
            reply_markup=None,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(
            "failed_to_approve_whitelist_request",
            request_id=str(checked_entity.pk),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.answer("❌ Sorry, something went wrong. Please try again later.", show_alert=True)


@router.callback_query(
    F.data.startswith("whitelist_request_reject:"),
    flags={
        "requires_linked_user": True,
        "staff_permission": "manage_members",
        "permission_entity": "whitelist_request",
    },
)
async def cb_handle_whitelist_request_reject(
    callback: CallbackQuery, user: RevelUser, tg_user: TelegramUser, checked_entity: WhitelistRequest
) -> None:
    """Handles rejecting a whitelist request (organizer action)."""
    assert isinstance(callback.message, Message)

    try:
        await sync_to_async(whitelist_service.reject_whitelist_request)(checked_entity, decided_by=user)
        await callback.message.edit_text(
            f"❌ Whitelist request from <b>{escape(checked_entity.user.get_display_name())}</b> "
            f"for <b>{escape(checked_entity.organization.name)}</b> has been <b>rejected</b>.",
            reply_markup=None,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(
            "failed_to_reject_whitelist_request",
            request_id=str(checked_entity.pk),
            user_id=str(user.id),
            error=error_summary(e),
            exception=traceback_without_text(e),
        )
        await callback.answer("❌ Sorry, something went wrong. Please try again later.", show_alert=True)
