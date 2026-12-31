"""Invitation-request callbacks follow the per-event staff override (#1917)."""

import typing as t
from unittest.mock import AsyncMock, patch

import pytest

from accounts.models import RevelUser
from events.models import (
    Event,
    EventInvitationRequest,
    Organization,
    OrganizationStaff,
    PermissionMap,
    PermissionsSchema,
)
from telegram.middleware import AuthorizationMiddleware
from telegram.models import TelegramUser
from telegram.tests.test_authorization_middleware import _get_tg_user, _make_cb_event, _make_flags_getter

pytestmark = pytest.mark.django_db(transaction=True)

FLAGS = {
    "requires_linked_user": True,
    "staff_permission": "invite_to_event",
    "permission_entity": "invitation_request",
}


async def _run(
    user: RevelUser, requester: RevelUser, event: Event, action: str
) -> tuple[AsyncMock, AsyncMock, dict[str, t.Any]]:
    handler = AsyncMock()
    tg_user: TelegramUser = await _get_tg_user(user)
    request = await EventInvitationRequest.objects.acreate(event=event, user=requester)
    cb = _make_cb_event(data=f"invitation_request_{action}:{request.pk}")
    data: dict[str, t.Any] = {"tg_user": tg_user}
    with patch("aiogram.dispatcher.flags.get_flag", side_effect=_make_flags_getter(FLAGS)):
        await AuthorizationMiddleware()(handler, cb, data)
    return handler, cb.answer, data


async def _staff(
    organization: Organization, user: RevelUser, default: bool, event: Event, override: bool | None
) -> None:
    """``override=None``: the event override names only another right."""
    permissions = PermissionsSchema(
        default=PermissionMap(invite_to_event=default),
        event_overrides={event.id: {"edit_event": True} if override is None else {"invite_to_event": override}},
    )
    await OrganizationStaff.objects.acreate(
        organization=organization, user=user, permissions=permissions.model_dump(mode="json")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "reject"])
async def test_override_grants_when_default_off(
    django_user: RevelUser, django_superuser: RevelUser, organization: Organization, private_event: Event, action: str
) -> None:
    await _staff(organization, django_user, default=False, event=private_event, override=True)
    handler, _, data = await _run(django_user, django_superuser, private_event, action)
    handler.assert_awaited_once()
    assert "checked_entity" in data


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "reject"])
async def test_override_revokes_when_default_on(
    django_user: RevelUser, django_superuser: RevelUser, organization: Organization, private_event: Event, action: str
) -> None:
    await _staff(organization, django_user, default=True, event=private_event, override=False)
    handler, answer, data = await _run(django_user, django_superuser, private_event, action)
    handler.assert_not_awaited()
    answer.assert_awaited_once()
    assert "checked_entity" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [True, False])
async def test_a_right_left_out_of_the_override_follows_the_default(
    django_user: RevelUser, django_superuser: RevelUser, organization: Organization, private_event: Event, default: bool
) -> None:
    await _staff(organization, django_user, default=default, event=private_event, override=None)
    handler, _, data = await _run(django_user, django_superuser, private_event, "accept")
    assert handler.await_count == int(default)
    assert ("checked_entity" in data) is default
