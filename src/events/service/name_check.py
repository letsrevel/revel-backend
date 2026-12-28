"""The name check against the blacklist, outside of eligibility: what staff see and when a register link starts.

A name that is similar to an entry without an account needs a check (see ``blacklist_fuzzy``). Staff see it on a
pending membership request and on an unlinked register entry. The automatic register link waits for it
(``member_register_linking.link_record``) and starts again from the functions here.
"""

import typing as t

from django.db import transaction
from django.db.models import Prefetch
from django.db.models.functions import Lower

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    MembershipRecord,
    Organization,
    OrganizationMembershipRequest,
    WhitelistRequest,
)
from events.service import blacklist_fuzzy

_ENTRIES_ATTR = "named_unlinked_blacklist_entries"
_APPROVED_ATTR = "approved_whitelist_requests"


def entries_prefetch() -> Prefetch[t.Any]:
    """Load the named unlinked entries once per organization, for rows that have an ``organization``."""
    return Prefetch(
        "organization__blacklist_entries", queryset=blacklist_fuzzy.named_unlinked_entries(), to_attr=_ENTRIES_ATTR
    )


def approved_whitelist_prefetch() -> Prefetch[t.Any]:
    """Load the approved whitelist requests once per organization, for rows that have an ``organization``."""
    return Prefetch(
        "organization__whitelist_requests",
        queryset=WhitelistRequest.objects.filter(status=WhitelistRequest.Status.APPROVED),
        to_attr=_APPROVED_ATTR,
    )


def _entry_name(entry: Blacklist) -> str:
    """The name of an entry as staff read it: first and last name, else the preferred name."""
    return " ".join(filter(None, [entry.first_name, entry.last_name])) or entry.preferred_name or ""


def similar_entries_for_request(request: OrganizationMembershipRequest) -> list[dict[str, t.Any]]:
    """The entries that a pending applicant resembles and is not cleared for.

    Answers only when the two prefetches above loaded the organization of ``request``; only the staff list does.
    """
    if request.status != OrganizationMembershipRequest.Status.PENDING:
        return []
    if not OrganizationMembershipRequest.organization.is_cached(request):
        return []
    entries: list[Blacklist] | None = getattr(request.organization, _ENTRIES_ATTR, None)
    if entries is None:
        return []
    approved: list[WhitelistRequest] = getattr(request.organization, _APPROVED_ATTR)
    if any(row.user_id == request.user_id for row in approved):
        return []
    return [
        {"id": entry.pk, "name": _entry_name(entry)}
        for entry, _score in blacklist_fuzzy.match_entries(request.user, entries)
    ]


def register_name_check_pending(record: MembershipRecord) -> bool:
    """Whether the name that staff typed into an unlinked entry is similar to a blacklist entry.

    Reads the entry and the blacklist only. It never reads an account, so it tells staff nothing about one.
    """
    if (
        record.user_id is not None
        or record.merged_into_id is not None
        or record.ended_reason == MembershipRecord.EndedReason.REVOKED
        or not record.email
    ):
        return False
    entries: t.Iterable[Blacklist] | None = None
    if MembershipRecord.organization.is_cached(record):
        entries = getattr(record.organization, _ENTRIES_ATTR, None)
    if entries is None:
        entries = blacklist_fuzzy.named_unlinked_entries().filter(organization_id=record.organization_id)
    return any(blacklist_fuzzy.get_name_match_score(record.full_name, entry) is not None for entry in entries)


def _queue_auto_link(user_id: str) -> None:
    """Queue ``events.auto_link_member_records`` for after the commit."""
    from events.tasks.member_register import auto_link_member_records  # lazy: the task imports the link service

    def queue() -> None:
        auto_link_member_records.delay(user_id)

    transaction.on_commit(queue, robust=True)


def queue_auto_link_for_user(user: RevelUser, organization: Organization) -> None:
    """Start the automatic link again when the organization has an unlinked entry with the user's email."""
    if (
        user.email
        and MembershipRecord.objects.unlinked().filter(organization=organization, email__iexact=user.email).exists()
    ):
        _queue_auto_link(str(user.pk))


def name_kept_a_link_waiting(names: t.Mapping[str, str], email: str) -> bool:
    """Whether an account with these ``names`` and ``email`` has a register entry that waits for the name check.

    Args:
        names: The first, last and preferred name before the change.
        email: The verified email of the account.
    """
    organizations = MembershipRecord.objects.unlinked().filter(email__iexact=email).values("organization_id")
    entries = blacklist_fuzzy.named_unlinked_entries().filter(organization_id__in=organizations)
    return bool(blacklist_fuzzy.match_entries(RevelUser(**names), entries))


def queue_auto_link_for_entries(organization: Organization, entries: t.Sequence[Blacklist]) -> None:
    """Start the automatic link again for the accounts whose names matched ``entries``.

    Call this BEFORE the entries are removed, renamed or linked to an account. Only accounts with a verified
    email that an unlinked register entry of the organization names are candidates.
    """
    unlinked = [entry for entry in entries if entry.user_id is None]
    if not unlinked:
        return
    emails = (
        MembershipRecord.objects.unlinked()
        .filter(organization=organization)
        .exclude(email="")
        .annotate(email_lower=Lower("email"))
        .values("email_lower")
    )
    accounts = RevelUser.objects.annotate(email_lower=Lower("email")).filter(
        email_lower__in=emails, email_verified=True, guest=False
    )
    for account in accounts:
        if blacklist_fuzzy.match_entries(account, unlinked):
            _queue_auto_link(str(account.pk))
