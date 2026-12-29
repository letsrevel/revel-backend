"""Bans of the persons of tickets for other people (#2072).

Whoever would be stopped when they buy their own ticket cannot be bought for (``BlacklistGate``). The door uses
:func:`is_person_banned` and :func:`needs_name_check`. Nothing here logs: a log line must not tie a person to a ban.
"""

import contextlib
import functools
import ipaddress
import operator
import typing as t
from collections.abc import Sequence
from contextvars import ContextVar

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Q
from django.utils.crypto import salted_hmac

from accounts.models import GlobalBan, RevelUser
from accounts.service.global_ban_service import email_ban_filter, is_email_globally_banned
from accounts.utils.email_normalization import normalize_email_for_matching
from events.day_member_errors import DayMemberLimitError
from events.models import Blacklist, Organization, OrganizationStaff, WhitelistRequest
from events.service import blacklist_fuzzy
from events.service.blacklist_service import is_email_hard_blacklisted
from events.utils.membership_access import eligible_memberships
from events.utils.visibility import shut_out_user_ids

_REFUSAL_SALT = "events.day_member.refusal"
_REFUSAL_WINDOW_SECONDS = 24 * 3600

_client_address: ContextVar[str] = ContextVar("day_member_client_address", default="")


@contextlib.contextmanager
def from_client(address: str) -> t.Iterator[None]:
    """Name the client address of an anonymous checkout, so that its refusals are counted on it too."""
    token = _client_address.set(address)
    try:
        yield
    finally:
        _client_address.reset(token)


def is_person_banned(organization: Organization, email: str) -> bool:
    """Whether the person with this address gets no membership in the organization.

    A blacklist entry with the address, a global ban, or an account with this verified address that is BANNED
    or hard-blacklisted in the organization.
    """
    if is_email_hard_blacklisted(organization, email) or is_email_globally_banned(email):
        return True
    accounts = RevelUser.objects.filter(email__iexact=email, email_verified=True).values("pk")
    return bool(shut_out_user_ids(organization, accounts))


def needs_name_check(organization: Organization, full_name: str) -> bool:
    """Whether the name is similar to a blacklist entry without an account. It tells staff, it blocks nothing."""
    entries = blacklist_fuzzy.named_unlinked_entries().filter(organization=organization)
    return any(blacklist_fuzzy.get_name_match_score(full_name, entry) is not None for entry in entries)


def _first_refused(organization: Organization, persons: Sequence[tuple[str, str]]) -> int | None:
    """The position of the first person who could not buy their own ticket.

    The number of queries does not depend on the persons, on their number, or on what matches.

    Args:
        organization: The organization of the event.
        persons: The cleaned name and address of each person, in the order of the cart. Not empty.

    Returns:
        The position in ``persons``, or None.
    """
    emails = [email for _name, email in persons]
    # One count per person, with the same conditions as the one-address lookups of ``is_person_banned``.
    listed = Blacklist.objects.filter(organization=organization).aggregate(
        **{f"p{i}": Count("pk", filter=Q(email__iexact=email)) for i, email in enumerate(emails)}
    )
    platform = GlobalBan.objects.aggregate(
        **{f"p{i}": Count("pk", filter=email_ban_filter(email)) for i, email in enumerate(emails)}
    )

    accounts = RevelUser.objects.filter(
        functools.reduce(operator.or_, (Q(email__iexact=email) for email in emails)), email_verified=True
    )
    ids = accounts.values("pk")  # a subquery: the queries below run with and without an account
    by_email: dict[str, set[t.Any]] = {}
    for pk, email in accounts.values_list("pk", "email"):
        by_email.setdefault(email.lower(), set()).add(pk)
    shut_out = shut_out_user_ids(organization, ids)
    # The owner and staff pass every gate (``PrivilegedAccessGate``).
    staff = set(
        OrganizationStaff.objects.filter(organization=organization, user_id__in=ids).values_list("user_id", flat=True)
    )
    privileged = staff | {organization.owner_id}
    # The exits of ``BlacklistGate`` from the name match.
    trusted = set(
        eligible_memberships().filter(organization=organization, user_id__in=ids).values_list("user_id", flat=True)
    )
    trusted.update(
        WhitelistRequest.objects.filter(
            organization=organization, user_id__in=ids, status=WhitelistRequest.Status.APPROVED
        ).values_list("user_id", flat=True)
    )
    entries = list(blacklist_fuzzy.named_unlinked_entries().filter(organization=organization))

    def refused(i: int, full_name: str, email: str) -> bool:
        account_ids = by_email.get(email.lower(), set())
        similar = any(blacklist_fuzzy.get_name_match_score(full_name, entry) is not None for entry in entries)
        if platform[f"p{i}"]:
            return True
        if account_ids & privileged:
            return False
        if listed[f"p{i}"] or account_ids & shut_out:
            return True
        return similar and not account_ids & trusted

    # Every person is judged before the first refusal is picked.
    verdicts = [refused(i, full_name, email) for i, (full_name, email) in enumerate(persons)]
    return verdicts.index(True) if True in verdicts else None


# --- The limit of refused checkouts ---


def _network(address: str) -> str:
    """One caller can use each address of an IPv6 /64, so the whole /64 counts as one."""
    try:
        if ipaddress.ip_address(address).version == 6:
            return str(ipaddress.ip_network(f"{address}/64", strict=False))
    except ValueError:  # not an address: count the text as it is
        pass
    return address


def _refusal_keys(buyer: RevelUser, anonymous: bool) -> list[str]:
    """The counters of one checkout. Keyed hashes: no address in the cache."""
    # Two counters: whoever only types an address must not use up the tries of its owner.
    proof = "typed" if anonymous else "proved"
    idents = [f"{proof}:{normalize_email_for_matching(buyer.email)}"]
    # An anonymous caller can invent a new buyer address for each try.
    if anonymous and (address := _client_address.get()):
        idents.append(f"ip:{_network(address)}")
    return [
        "day-member-refusal:" + salted_hmac(_REFUSAL_SALT, ident, algorithm="sha256").hexdigest() for ident in idents
    ]


def _count(key: str) -> int:
    cache.add(key, 0, timeout=_REFUSAL_WINDOW_SECONDS)
    try:
        return int(cache.incr(key))
    except ValueError:  # expired between add() and incr()
        cache.add(key, 1, timeout=_REFUSAL_WINDOW_SECONDS)
        return 1


def _give_back(keys: list[str]) -> None:
    for key in keys:
        with contextlib.suppress(ValueError):  # expired
            cache.decr(key)


def first_refused_within_limit(
    buyer: RevelUser, organization: Organization, persons: Sequence[tuple[str, str]], *, anonymous: bool
) -> int | None:
    """:func:`_first_refused`, for a buyer who has refusals left in the last 24 h.

    The place is taken before the lookup and given back when nobody is refused. So parallel checkouts cannot
    test more lists than the limit allows. The cache keeps the count when the checkout rolls back.

    Args:
        buyer: The buyer.
        organization: The organization of the event.
        persons: As for :func:`_first_refused`.
        anonymous: The buyer did not prove their address: the client address is counted too.

    Returns:
        The position of the first refused person, or None.

    Raises:
        DayMemberLimitError: The limit is reached. No lookup of a ban ran.
    """
    keys = _refusal_keys(buyer, anonymous)
    counts = [_count(key) for key in keys]
    if max(counts) > settings.DAY_MEMBER_MAX_REFUSALS_DAILY:
        _give_back(keys)
        raise DayMemberLimitError()
    index = _first_refused(organization, persons)
    if index is None:
        _give_back(keys)
    return index
