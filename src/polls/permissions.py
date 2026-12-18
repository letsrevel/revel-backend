"""Object-level permission classes for the polls API.

Mirrors :mod:`events.controllers.permissions`: each class inherits from
:class:`events.controllers.permissions.RootPermission` and implements
``has_object_permission`` so that Django Ninja Extra evaluates the check
against the resolved poll instance returned by
``self.get_object_or_exception(qs, pk=...)``.
"""

import typing as t
from uuid import UUID

from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja_extra import ControllerBase
from ninja_extra.exceptions import PermissionDenied

from events.controllers.permissions import PermissionMapPermission, RootPermission, scope_allows
from events.models.organization import Organization
from polls.models import Poll


class PollPermission(PermissionMapPermission):
    """Generic poll-action permission.

    Delegates to ``Poll.organization.has_org_permission(user_id, action, event_id=poll.event_id)``
    with the action passed at construction time (e.g. ``"manage_polls"``). The override for the
    poll's event decides (#1917); a poll without an event uses the default map.
    The ``action`` is constrained to a real ``PermissionMap`` key (see #683).
    """

    def has_object_permission(
        self,
        request: HttpRequest,
        controller: ControllerBase,
        obj: Poll,
    ) -> bool:
        """Return True iff ``request.user`` has ``self.action`` on the poll's organization."""
        scope_allows(request, self.action)
        return obj.organization.has_org_permission(t.cast(UUID, request.user.id), self.action, event_id=obj.event_id)


def require_manage_polls_on_target_event(
    request: HttpRequest, organization: Organization, event_id: UUID | None
) -> None:
    """Require ``manage_polls`` for the event a poll is created on or moved to (#1917).

    ``PollPermission`` checks the poll's current event. A create or an event change also acts on the
    target event, so the target's override decides too; ``None`` (a poll of the organization) uses the
    default map. Without this, an override on one event could place a poll on another event.

    Raises:
        PermissionDenied: The user lacks ``manage_polls`` for the target.
    """
    if not organization.has_org_permission(t.cast(UUID, request.user.id), "manage_polls", event_id=event_id):
        raise PermissionDenied()


class IsPollOrganizationOwner(RootPermission):
    """Restricts an action on a poll to the owner of its organization.

    Raises :class:`PermissionDenied` (rather than returning False) so the
    framework surfaces a 403 with a meaningful message instead of falling
    through to a generic ``permissions failed`` error.
    """

    def __init__(self) -> None:
        """Bind the action to ``"is_owner"`` for diagnostic logging."""
        super().__init__(action="is_owner")

    def has_object_permission(
        self,
        request: HttpRequest,
        controller: ControllerBase,
        obj: Poll,
    ) -> bool:
        """Return True iff ``request.user`` owns the poll's organization."""
        if obj.organization.owner_id == request.user.id:
            return True
        raise PermissionDenied(str(_("Only the organization owner can perform this action.")))


__all__ = ["IsPollOrganizationOwner", "PollPermission"]
