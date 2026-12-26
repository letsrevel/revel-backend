"""Masked account projection for staff-facing responses.

When the only rows tying an account to an organization were created by staff (box-office ticket,
staff RSVP, staff-made invitation), staff see only what they supplied: the email address and the
name they typed. Everything else on the profile is withheld. See ``events.service.holder_visibility``.
"""

import typing as t
from uuid import UUID

from django.utils.translation import gettext as _
from ninja import Schema

from accounts.models import RevelUser
from common.authentication import OAuthPrincipal
from common.signing import get_file_url


class StaffViewUserSchema(Schema):
    """An account as staff may see it: ``known`` is False for an account staff alone linked in."""

    id: UUID
    known: bool
    # True when the account was deleted but kept for its tickets: only the kept holder name and email remain.
    erased: bool = False
    display_name: str
    email: str | None = None
    phone_number: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    preferred_name: str | None = None
    pronouns: str | None = None
    bio: str | None = None
    profile_picture_url: str | None = None
    profile_picture_thumbnail_url: str | None = None
    profile_picture_preview_url: str | None = None


def viewer_sees_phone(context: t.Any, organization_id: UUID) -> bool:
    """Whether the caller holds ``manage_members`` in the organization (owner included); no request: False.

    Every staff view uses this rule for phone numbers. An app token also needs the scope of ``manage_members``,
    as in ``OrganizationPermission``. The answer is kept on the request, so a list asks once.
    """
    request = context.get("request") if context else None
    if request is None:
        return False
    principal = getattr(request, "auth", None)
    if isinstance(principal, OAuthPrincipal):
        from oauth.scopes import scopes_for_key

        if not scopes_for_key("manage_members") & principal.scopes:
            return False
    answers: dict[UUID, bool] = request.__dict__.setdefault("_sees_phone", {})
    if organization_id not in answers:
        from events.models import Organization

        organization = Organization.objects.only("owner_id").get(pk=organization_id)
        answers[organization_id] = organization.has_org_permission(request.user.id, "manage_members")
    return answers[organization_id]


def member_view_user(user: RevelUser, context: t.Any, organization_id: UUID) -> RevelUser:
    """``user`` for a nested ``MemberUserSchema``, marked with whether the caller sees the phone number.

    It returns the account and not a built schema: ninja resolves a nested schema again from what it gets,
    and the picture URLs need the account.
    """
    setattr(user, "phone_visible", viewer_sees_phone(context, organization_id))
    return user


def staff_view_user(
    user: RevelUser, *, known: bool, supplied_name: str = "", include_phone: bool = False, holder_email: str = ""
) -> StaffViewUserSchema:
    """Project ``user`` for staff.

    Args:
        user: The account behind the row.
        known: Whether the account acted toward the organization (``holder_known``).
        supplied_name: The name staff supplied on the row (e.g. the ticket's guest name).
        include_phone: Whether to include the phone number of a known account (``viewer_sees_phone``).
        holder_email: The holder email kept on the row when the account is erased.
    """
    if user.erased_at:
        return StaffViewUserSchema(
            id=user.id,
            known=known,
            erased=True,
            # The kept name, else the kept email (what staff saw for a holder they did not know), never profile data.
            display_name=supplied_name or holder_email or _("Deleted user"),
            email=holder_email or None,
        )
    if not known:
        return StaffViewUserSchema(id=user.id, known=False, display_name=supplied_name or user.email, email=user.email)
    return StaffViewUserSchema(
        id=user.id,
        known=True,
        display_name=user.display_name,
        email=user.email,
        phone_number=user.phone_number if include_phone else None,
        first_name=user.first_name,
        last_name=user.last_name,
        preferred_name=user.preferred_name,
        pronouns=user.pronouns,
        bio=user.bio,
        profile_picture_url=get_file_url(user.profile_picture),
        profile_picture_thumbnail_url=get_file_url(user.profile_picture_thumbnail),
        profile_picture_preview_url=get_file_url(user.profile_picture_preview),
    )


def resolve_staff_view_user(
    obj: t.Any,
    organization_id: t.Callable[[t.Any], UUID],
    *,
    supplied_name: str = "",
    include_phone: bool = False,
) -> StaffViewUserSchema:
    """Resolver helper for a row with a ``user``: reads the row's ``holder_known`` annotation.

    List endpoints annotate with ``annotate_holder_known`` so this costs no query per row. A row
    without the annotation (a single object built elsewhere) is judged on the spot.
    """
    user: RevelUser = obj.user
    known = getattr(obj, "holder_known", None)
    if known is None:
        from events.models import Organization
        from events.service.holder_visibility import is_known_holder

        known = is_known_holder(Organization(pk=organization_id(obj)), user)
    return staff_view_user(
        user,
        known=bool(known),
        supplied_name=supplied_name,
        include_phone=include_phone,
        holder_email=getattr(obj, "holder_email", ""),
    )
