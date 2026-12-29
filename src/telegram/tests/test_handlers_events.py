# src/telegram/tests/test_handlers_events.py
import typing as t
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    Event,
    EventInvitationRequest,
    EventRSVP,
    EventWaitList,
    Organization,
    Ticket,
    TicketTier,
    WhitelistRequest,
)
from events.service.event_manager import EventUserEligibility, NextStep, UserIsIneligibleError
from events.service.membership_manager import MembershipApplicationIneligibleError
from events.service.membership_manager.enums import MembershipNextStep, MembershipReasonCode
from events.service.membership_manager.types import MembershipEligibility
from events.suppression import suppress_event_notifications
from telegram.models import TelegramUser
from telegram.routers.events import (
    cb_handle_become_member,
    cb_handle_invitation_request_accept,
    cb_handle_invitation_request_reject,
    cb_handle_join_waitlist,
    cb_handle_request_invitation,
    cb_handle_rsvp,
    cb_handle_whitelist_request_approve,
    cb_handle_whitelist_request_reject,
)

pytestmark = pytest.mark.django_db(transaction=True)


# ── helpers ──────────────────────────────────────────────────────────


async def _get_tg_user(user: RevelUser) -> TelegramUser:
    return await TelegramUser.objects.select_related("user").aget(user=user)


async def _make_event_visible(event: Event, *, waitlist_open: bool) -> None:
    """Make the event publicly visible (PUBLIC + OPEN) so a plain user can resolve it.

    Suppress event notifications: flipping DRAFT -> OPEN fires the EVENT_OPEN signal, whose
    on_commit task dispatch runs immediately under async ORM (no test transaction to roll
    back) and would try to reach the Celery broker.
    """
    event.visibility = Event.Visibility.PUBLIC
    event.status = Event.EventStatus.OPEN
    event.waitlist_open = waitlist_open
    with suppress_event_notifications():
        await event.asave(update_fields=["visibility", "status", "waitlist_open"])


async def _make_org_visible(organization: Organization) -> None:
    """Make the organization publicly visible so a plain user can resolve it."""
    organization.visibility = Organization.Visibility.PUBLIC
    await organization.asave(update_fields=["visibility"])


async def _blacklist(organization: Organization, user: RevelUser) -> None:
    await Blacklist.objects.acreate(organization=organization, user=user, created_by_id=organization.owner_id)


# ── cb_handle_rsvp ──────────────────────────────────────────────────


class TestHandleRsvp:
    @pytest.mark.asyncio
    async def test_rsvp_yes(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:yes"

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            mock_handler = MagicMock()
            mock_handler.rsvp = MagicMock()
            mock_get_handler.return_value = mock_handler

            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        mock_callback_query.message.answer.assert_awaited_once()
        text = mock_callback_query.message.answer.call_args.args[0]
        assert "confirming your presence" in text
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rsvp_no(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:no"

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            mock_handler = MagicMock()
            mock_handler.rsvp = MagicMock()
            mock_get_handler.return_value = mock_handler

            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "No hard feelings" in text

    @pytest.mark.asyncio
    async def test_rsvp_maybe(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:maybe"

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            mock_handler = MagicMock()
            mock_handler.rsvp = MagicMock()
            mock_get_handler.return_value = mock_handler

            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "let us know at a later time" in text

    @pytest.mark.asyncio
    async def test_rsvp_ineligible_join_waitlist(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """When user is ineligible with JOIN_WAITLIST next step, show waitlist keyboard."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:yes"

        eligibility = EventUserEligibility(
            allowed=False,
            event_id=private_event.id,
            reason="Event is full",
            next_step=NextStep.JOIN_WAITLIST,
        )
        error = UserIsIneligibleError("Ineligible", eligibility)

        with (
            patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler,
            patch("telegram.routers.events.get_event_eligible_keyboard") as mock_keyboard,
        ):
            mock_handler = MagicMock()
            mock_handler.rsvp = MagicMock(side_effect=error)
            mock_get_handler.return_value = mock_handler
            mock_keyboard.return_value = MagicMock()

            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "currently full" in text
        assert "waitlist" in text.lower()
        mock_keyboard.assert_called_once()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rsvp_ineligible_generic(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """When user is ineligible with a non-waitlist reason, show generic error."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:yes"

        eligibility = EventUserEligibility(
            allowed=False,
            event_id=private_event.id,
            reason="You must be a member",
            next_step=NextStep.BECOME_MEMBER,
        )
        error = UserIsIneligibleError("Ineligible", eligibility)

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            mock_handler = MagicMock()
            mock_handler.rsvp = MagicMock(side_effect=error)
            mock_get_handler.return_value = mock_handler

            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not eligible" in text
        assert "You must be a member" in text
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.parametrize("answer", ["yes", "no", "maybe"])
    @pytest.mark.asyncio
    async def test_rsvp_event_with_a_required_checkbox(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
        answer: str,
    ) -> None:
        """The bot cannot show the boxes (#2071): a "yes" gets a link to the event page, "no"/"maybe" pass."""
        tg_user = await _get_tg_user(django_user)
        private_event.checkboxes = [{"text": "I accept the rules.", "required": True}]
        private_event.event_type = Event.EventType.PUBLIC
        private_event.requires_ticket = False
        await private_event.asave(update_fields=["checkboxes", "event_type", "requires_ticket"])
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"rsvp:{private_event.id}:{answer}"

        await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        rsvp = await EventRSVP.objects.filter(event=private_event, user=django_user).afirst()
        if answer == "yes":
            assert rsvp is None
            assert f'/events/{private_event.id}"' in text
        else:
            assert rsvp is not None and rsvp.status == answer
            assert "/events/" not in text
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rsvp_invisible_event(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """An event the user cannot see is not resolved and the RSVP handler never runs."""
        tg_user = await _get_tg_user(django_user)
        mock_callback_query.data = f"rsvp:{private_event.id}:yes"

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        mock_get_handler.assert_not_awaited()
        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not available" in text.lower()
        mock_callback_query.answer.assert_awaited_once()


# ── cb_handle_request_invitation ─────────────────────────────────────


class TestHandleRequestInvitation:
    @pytest.mark.asyncio
    async def test_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"request_invitation:{private_event.id}"

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.create_invitation_request = MagicMock()

            await cb_handle_request_invitation(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "invitation request" in text.lower()
        assert private_event.name in text

    @pytest.mark.asyncio
    async def test_event_name_is_html_escaped(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """Names are interpolated into HTML-mode messages, so markup in them must be escaped."""
        private_event.name = '<a href="https://example.com">x</a>'
        await private_event.asave(update_fields=["name"])
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"request_invitation:{private_event.id}"

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.create_invitation_request = MagicMock()

            await cb_handle_request_invitation(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "<a href" not in text
        assert "&lt;a href=" in text

    @pytest.mark.asyncio
    async def test_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        mock_callback_query.data = f"request_invitation:{private_event.id}"

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.create_invitation_request = MagicMock(side_effect=Exception("DB error"))

            await cb_handle_request_invitation(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "something went wrong" in text.lower()

    @pytest.mark.asyncio
    async def test_invisible_event(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """An event the user cannot see yields no invitation request."""
        tg_user = await _get_tg_user(django_user)
        mock_callback_query.data = f"request_invitation:{private_event.id}"

        await cb_handle_request_invitation(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not available" in text.lower()
        assert not await EventInvitationRequest.objects.filter(event=private_event, user=django_user).aexists()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blacklisted_user_cannot_act_on_a_public_event(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """Visible to everyone else, but the organization blacklisted this account: nothing is created."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        await _blacklist(private_event.organization, django_user)
        mock_callback_query.data = f"request_invitation:{private_event.id}"

        await cb_handle_request_invitation(mock_callback_query, user=django_user, tg_user=tg_user)

        assert "not available" in mock_callback_query.message.answer.call_args.args[0].lower()
        assert not await EventInvitationRequest.objects.filter(event=private_event, user=django_user).aexists()

    @pytest.mark.asyncio
    async def test_blacklisted_user_cannot_rsvp(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)
        await _blacklist(private_event.organization, django_user)
        mock_callback_query.data = f"rsvp:{private_event.id}:yes"

        with patch("telegram.routers.events.get_ticket_handler", new_callable=AsyncMock) as mock_get_handler:
            await cb_handle_rsvp(mock_callback_query, user=django_user, tg_user=tg_user)

        mock_get_handler.assert_not_awaited()
        assert "not available" in mock_callback_query.message.answer.call_args.args[0].lower()


# ── cb_handle_become_member ──────────────────────────────────────────


class TestHandleBecomeMember:
    @pytest.mark.asyncio
    async def test_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_org_visible(organization)
        mock_callback_query.data = f"become_member:{organization.id}"

        with patch("telegram.routers.events.organization_service") as mock_svc:
            mock_svc.create_membership_request = MagicMock()

            await cb_handle_become_member(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "membership request" in text.lower()
        assert organization.name in text

    @pytest.mark.asyncio
    async def test_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_org_visible(organization)
        mock_callback_query.data = f"become_member:{organization.id}"

        with patch("telegram.routers.events.organization_service") as mock_svc:
            mock_svc.create_membership_request = MagicMock(side_effect=Exception("Nope"))

            await cb_handle_become_member(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "something went wrong" in text.lower()

    @pytest.mark.asyncio
    async def test_incomplete_profile_asks_to_complete_profile(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        organization: Organization,
    ) -> None:
        """A refusal for an incomplete profile gets the complete-profile answer, not the generic error (#1853)."""
        tg_user = await _get_tg_user(django_user)
        await _make_org_visible(organization)
        mock_callback_query.data = f"become_member:{organization.id}"
        eligibility = MembershipEligibility(
            allowed=False,
            organization_id=organization.id,
            reason_code=MembershipReasonCode.REQUIRES_FULL_PROFILE,
            next_step=MembershipNextStep.COMPLETE_PROFILE,
            missing_profile_fields=["profile_picture"],
        )

        with patch("telegram.routers.events.organization_service") as mock_svc:
            mock_svc.create_membership_request = MagicMock(
                side_effect=MembershipApplicationIneligibleError("Requires full profile.", eligibility)
            )

            await cb_handle_become_member(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "complete profile" in text.lower()
        assert "something went wrong" not in text.lower()

    @pytest.mark.asyncio
    async def test_invisible_organization(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        organization: Organization,
    ) -> None:
        """An organization the user cannot see yields no membership request."""
        tg_user = await _get_tg_user(django_user)
        mock_callback_query.data = f"become_member:{organization.id}"

        with patch("telegram.routers.events.organization_service") as mock_svc:
            await cb_handle_become_member(mock_callback_query, user=django_user, tg_user=tg_user)

        mock_svc.create_membership_request.assert_not_called()
        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not available" in text.lower()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blacklisted_user_cannot_request_membership(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_org_visible(organization)
        await _blacklist(organization, django_user)
        mock_callback_query.data = f"become_member:{organization.id}"

        with patch("telegram.routers.events.organization_service") as mock_svc:
            await cb_handle_become_member(mock_callback_query, user=django_user, tg_user=tg_user)

        mock_svc.create_membership_request.assert_not_called()
        assert "not available" in mock_callback_query.message.answer.call_args.args[0].lower()


# ── cb_handle_join_waitlist ──────────────────────────────────────────


class TestHandleJoinWaitlist:
    @pytest.mark.asyncio
    async def test_join_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """A user eligible-except-for-capacity on a visible event joins the waitlist."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=True)

        eligibility = EventUserEligibility(
            allowed=False,
            event_id=private_event.id,
            reason="Event is full",
            next_step=NextStep.JOIN_WAITLIST,
        )

        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        with (
            patch("telegram.routers.events.EligibilityService") as mock_eligibility_service,
            patch("telegram.routers.events.enqueue_waitlist_processing"),
        ):
            mock_eligibility_service.return_value.check_eligibility.return_value = eligibility
            await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "on the waitlist" in text.lower()
        assert await EventWaitList.objects.filter(event=private_event, user=django_user).aexists()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ineligible_user_not_added_to_waitlist(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """A user blocked by a non-capacity gate cannot join the waitlist (no seat-squatting).

        Guards the security fix: even on a visible event, the bot runs the full eligibility
        pipeline and only joins when capacity is the sole obstacle.
        """
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=True)

        eligibility = EventUserEligibility(
            allowed=False,
            event_id=private_event.id,
            reason="You must be a member",
            next_step=NextStep.BECOME_MEMBER,
        )

        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        with patch("telegram.routers.events.EligibilityService") as mock_eligibility_service:
            mock_eligibility_service.return_value.check_eligibility.return_value = eligibility
            await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not eligible" in text.lower()
        assert not await EventWaitList.objects.filter(event=private_event, user=django_user).aexists()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_already_on_waitlist(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=True)
        await EventWaitList.objects.acreate(event=private_event, user=django_user)

        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "already on the waitlist" in text.lower()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_waitlist_not_open(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=False)

        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not currently open" in text.lower()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invisible_event_is_not_joinable(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
    ) -> None:
        """A user who cannot see the event must not be able to waitlist it by ID.

        Guards the security fix: the bot resolves via Event.objects.for_user(), so a
        PRIVATE event the user is neither invited to nor a member/staff of is rejected
        before any waitlist row is created (no seat-squatting on hidden events).
        """
        tg_user = await _get_tg_user(django_user)
        # private_event stays PRIVATE/DRAFT; django_user has no invitation/membership.
        private_event.waitlist_open = True
        await private_event.asave(update_fields=["waitlist_open"])

        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        assert "not available" in text.lower()
        assert not await EventWaitList.objects.filter(event=private_event, user=django_user).aexists()
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kind", "has_place"),
        [
            (EventRSVP.RsvpStatus.YES, True),
            (Ticket.TicketStatus.ACTIVE, True),
            (Ticket.TicketStatus.PENDING, True),
            (EventRSVP.RsvpStatus.MAYBE, False),
            (EventRSVP.RsvpStatus.NO, False),
            (Ticket.TicketStatus.CANCELLED, False),
        ],
    )
    async def test_join_depends_on_having_a_place(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
        kind: str,
        has_place: bool,
    ) -> None:
        """A person with a place gets no waitlist entry."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=True)
        if kind in EventRSVP.RsvpStatus.values:
            await EventRSVP.objects.acreate(event=private_event, user=django_user, status=kind)
        else:
            tier = await TicketTier.objects.acreate(event=private_event, name="Place")
            await Ticket.objects.acreate(
                event=private_event, user=django_user, tier=tier, guest_name="Guest", status=kind
            )
        eligibility = EventUserEligibility(
            allowed=False, event_id=private_event.id, reason="Event is full", next_step=NextStep.JOIN_WAITLIST
        )
        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        with (
            patch("telegram.routers.events.EligibilityService") as mock_eligibility_service,
            patch("telegram.routers.events.enqueue_waitlist_processing") as mock_enqueue,
        ):
            mock_eligibility_service.return_value.check_eligibility.return_value = eligibility
            await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        text = mock_callback_query.message.answer.call_args.args[0]
        joined = await EventWaitList.objects.filter(event=private_event, user=django_user).aexists()
        assert joined is not has_place
        assert ("already attending <b>Test Event</b>" in text) is has_place
        assert mock_enqueue.called is not has_place
        mock_callback_query.answer.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("eligibility_fields", "answer"),
        [
            ({"allowed": True}, "already attending"),
            ({"allowed": False, "reason": "Blocked by a gate", "next_step": None}, "Blocked by a gate"),
        ],
        ids=["free_places", "other_gate"],
    )
    async def test_answer_to_a_person_with_a_place(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        private_event: Event,
        eligibility_fields: dict[str, t.Any],
        answer: str,
    ) -> None:
        """The place answers before "register directly", and a gate that blocks the person before the place."""
        tg_user = await _get_tg_user(django_user)
        await _make_event_visible(private_event, waitlist_open=True)
        await EventRSVP.objects.acreate(event=private_event, user=django_user, status=EventRSVP.RsvpStatus.YES)
        mock_callback_query.data = f"join_waitlist:{private_event.id}"

        with patch("telegram.routers.events.EligibilityService") as mock_eligibility_service:
            mock_eligibility_service.return_value.check_eligibility.return_value = EventUserEligibility(
                event_id=private_event.id, **eligibility_fields
            )
            await cb_handle_join_waitlist(mock_callback_query, user=django_user, tg_user=tg_user)

        assert answer in mock_callback_query.message.answer.call_args.args[0]
        assert not await EventWaitList.objects.filter(event=private_event, user=django_user).aexists()


# ── cb_handle_invitation_request_accept ──────────────────────────────


class TestHandleInvitationRequestAccept:
    @pytest.mark.asyncio
    async def test_accept_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await EventInvitationRequest.objects.acreate(event=private_event, user=django_user)
        # Pre-fetch related objects for display_name access
        request = await EventInvitationRequest.objects.select_related("user", "event").aget(pk=request.pk)

        mock_callback_query.data = f"invitation_request_accept:{request.pk}"

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.approve_invitation_request = MagicMock()

            await cb_handle_invitation_request_accept(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.message.edit_text.assert_awaited_once()
        text = mock_callback_query.message.edit_text.call_args.args[0]
        assert "accepted" in text.lower()
        mock_svc.approve_invitation_request.assert_called_once_with(request, decided_by=django_superuser)

    @pytest.mark.asyncio
    async def test_accept_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await EventInvitationRequest.objects.acreate(event=private_event, user=django_user)
        request = await EventInvitationRequest.objects.select_related("user", "event").aget(pk=request.pk)

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.approve_invitation_request = MagicMock(side_effect=Exception("fail"))

            await cb_handle_invitation_request_accept(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.answer.assert_awaited_once()
        call_kwargs = mock_callback_query.answer.call_args
        assert "something went wrong" in call_kwargs.args[0].lower()
        assert call_kwargs.kwargs["show_alert"] is True


# ── cb_handle_invitation_request_reject ──────────────────────────────


class TestHandleInvitationRequestReject:
    @pytest.mark.asyncio
    async def test_reject_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await EventInvitationRequest.objects.acreate(event=private_event, user=django_user)
        request = await EventInvitationRequest.objects.select_related("user", "event").aget(pk=request.pk)

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.reject_invitation_request = MagicMock()

            await cb_handle_invitation_request_reject(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.message.edit_text.assert_awaited_once()
        text = mock_callback_query.message.edit_text.call_args.args[0]
        assert "rejected" in text.lower()
        mock_svc.reject_invitation_request.assert_called_once_with(request, decided_by=django_superuser)

    @pytest.mark.asyncio
    async def test_reject_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        private_event: Event,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await EventInvitationRequest.objects.acreate(event=private_event, user=django_user)
        request = await EventInvitationRequest.objects.select_related("user", "event").aget(pk=request.pk)

        with patch("telegram.routers.events.event_service") as mock_svc:
            mock_svc.reject_invitation_request = MagicMock(side_effect=Exception("fail"))

            await cb_handle_invitation_request_reject(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.answer.assert_awaited_once()
        assert "something went wrong" in mock_callback_query.answer.call_args.args[0].lower()


# ── cb_handle_whitelist_request_approve ──────────────────────────────


class TestHandleWhitelistRequestApprove:
    @pytest.mark.asyncio
    async def test_approve_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await WhitelistRequest.objects.acreate(organization=organization, user=django_user)
        request = await WhitelistRequest.objects.select_related("user", "organization").aget(pk=request.pk)

        with patch("telegram.routers.events.whitelist_service") as mock_svc:
            mock_svc.approve_whitelist_request = MagicMock()

            await cb_handle_whitelist_request_approve(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.message.edit_text.assert_awaited_once()
        text = mock_callback_query.message.edit_text.call_args.args[0]
        assert "approved" in text.lower()
        mock_svc.approve_whitelist_request.assert_called_once_with(request, decided_by=django_superuser)

    @pytest.mark.asyncio
    async def test_approve_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await WhitelistRequest.objects.acreate(organization=organization, user=django_user)
        request = await WhitelistRequest.objects.select_related("user", "organization").aget(pk=request.pk)

        with patch("telegram.routers.events.whitelist_service") as mock_svc:
            mock_svc.approve_whitelist_request = MagicMock(side_effect=Exception("boom"))

            await cb_handle_whitelist_request_approve(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.answer.assert_awaited_once()
        assert "something went wrong" in mock_callback_query.answer.call_args.args[0].lower()


# ── cb_handle_whitelist_request_reject ───────────────────────────────


class TestHandleWhitelistRequestReject:
    @pytest.mark.asyncio
    async def test_reject_success(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await WhitelistRequest.objects.acreate(organization=organization, user=django_user)
        request = await WhitelistRequest.objects.select_related("user", "organization").aget(pk=request.pk)

        with patch("telegram.routers.events.whitelist_service") as mock_svc:
            mock_svc.reject_whitelist_request = MagicMock()

            await cb_handle_whitelist_request_reject(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.message.edit_text.assert_awaited_once()
        text = mock_callback_query.message.edit_text.call_args.args[0]
        assert "rejected" in text.lower()
        mock_svc.reject_whitelist_request.assert_called_once_with(request, decided_by=django_superuser)

    @pytest.mark.asyncio
    async def test_reject_service_failure(
        self,
        mock_callback_query: AsyncMock,
        django_user: RevelUser,
        django_superuser: RevelUser,
        organization: Organization,
    ) -> None:
        tg_user_superuser = await _get_tg_user(django_superuser)
        request = await WhitelistRequest.objects.acreate(organization=organization, user=django_user)
        request = await WhitelistRequest.objects.select_related("user", "organization").aget(pk=request.pk)

        with patch("telegram.routers.events.whitelist_service") as mock_svc:
            mock_svc.reject_whitelist_request = MagicMock(side_effect=Exception("boom"))

            await cb_handle_whitelist_request_reject(
                mock_callback_query, user=django_superuser, tg_user=tg_user_superuser, checked_entity=request
            )

        mock_callback_query.answer.assert_awaited_once()
        assert "something went wrong" in mock_callback_query.answer.call_args.args[0].lower()


# ── cb_handle_pending_status ─────────────────────────────────────────


class TestHandlePendingStatus:
    @pytest.mark.asyncio
    async def test_acknowledges_tap_without_side_effects(self, mock_callback_query: AsyncMock) -> None:
        """Tapping a status-only button just answers the callback query."""
        from telegram.routers.events import cb_handle_pending_status

        await cb_handle_pending_status(mock_callback_query)

        mock_callback_query.answer.assert_awaited_once()
        mock_callback_query.message.answer.assert_not_called()
