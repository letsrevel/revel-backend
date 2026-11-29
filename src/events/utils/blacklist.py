"""Pure query helpers for blacklist-related model managers.

This module is intentionally side-effect free and contains only query
helpers that are safely importable from model managers (which must not
depend on the service layer). See ``events/CLAUDE.md`` for the rule:
``controllers → services → models/utils``.
"""

import typing as t

from django.db.models import Q

if t.TYPE_CHECKING:
    from uuid import UUID

    from django.db.models import QuerySet

    from accounts.models import RevelUser
    from events.models import Blacklist


def telegram_username_match(user: "RevelUser") -> Q:
    """A ``Q`` on ``Blacklist.telegram_username`` that matches any of the user's Telegram handles, ignoring case.

    ``Blacklist.save`` stores the handle in lowercase, but a write that skips ``save`` (a queryset update, a
    data migration) can store mixed case. ``__in`` with lowercased values is case-sensitive on the column, so
    each handle is an ``iexact`` term (#1606). An empty ``Q`` when the user has no handle.
    """
    q = Q()
    for handle in user.telegram_users.values_list("telegram_username", flat=True):
        if handle:
            q |= Q(telegram_username__iexact=handle)
    return q


def get_hard_blacklisted_org_ids(user: "RevelUser") -> "QuerySet[Blacklist, UUID]":
    """Get organization IDs where user is hard-blacklisted.

    Used by for_user() managers to exclude blacklisted organizations.

    Args:
        user: The user to check

    Returns:
        ValuesQuerySet of organization IDs
    """
    # Imported lazily to avoid circular imports at model-loading time.
    from events.models import Blacklist

    q = Q(user=user)

    if user.email:
        q |= Q(email__iexact=user.email)

    if user.phone_number:
        q |= Q(phone_number=user.phone_number)

    q |= telegram_username_match(user)

    return Blacklist.objects.filter(q).values_list("organization_id", flat=True)


def users_matching_entries(entries: "QuerySet[Blacklist]") -> "QuerySet[RevelUser]":
    """Accounts that ``entries`` hard-match: the entry's user FK, or its email (case-insensitive), phone or telegram.

    The single definition of the account-side match, shared by the bulk exclusion helper and the
    consequences applied to existing staff/members when a manual entry is added.
    """
    from django.db.models import Exists, OuterRef
    from django.db.models.functions import Lower

    from accounts.models import RevelUser
    from telegram.models import TelegramUser

    telegram = TelegramUser.objects.filter(user=OuterRef("pk"), telegram_username__isnull=False).annotate(
        handle=Lower("telegram_username")
    )
    return RevelUser.objects.filter(
        Q(pk__in=entries.filter(user__isnull=False).values("user_id"))
        | (~Q(email="") & Exists(entries.filter(email__iexact=OuterRef("email"))))
        | (
            Q(phone_number__isnull=False)
            & ~Q(phone_number="")
            & Exists(entries.filter(phone_number=OuterRef("phone_number")))
        )
        | Exists(telegram.filter(Exists(entries.filter(telegram_username__iexact=OuterRef("handle")))))
    )


def get_hard_blacklisted_user_ids(
    organization_id: "UUID", candidate_ids: "t.Iterable[UUID] | QuerySet[RevelUser, UUID] | None" = None
) -> "QuerySet[RevelUser, UUID]":
    """User IDs hard-blacklisted in an organization (bulk twin of ``check_user_hard_blacklisted``).

    Matches the same way: the entry's user FK, or its email (case-insensitive), phone number or telegram
    username against the account's. A blacklist never creates a membership row, so any code that must
    exclude banned people looks here, not at ``OrganizationMember``.

    Args:
        organization_id: The organization whose blacklist to read
        candidate_ids: Optional account ids (or a subquery) to narrow the scan to

    Returns:
        ValuesQuerySet of account IDs
    """
    from events.models import Blacklist

    users = users_matching_entries(Blacklist.objects.filter(organization_id=organization_id))
    if candidate_ids is not None:
        users = users.filter(pk__in=candidate_ids)
    return users.values_list("pk", flat=True)
