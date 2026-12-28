"""Service layer for blacklist management.

This module provides functions for managing organization blacklists,
including adding/removing entries, checking blacklist status, and
performing fuzzy name matching.

Lock order
----------
``RevelUser`` -> ``Organization`` (``lock_organization_for_staff_changes``) -> ``Blacklist`` rows. A path that holds
an organization or blacklist lock must never lock a ``RevelUser`` afterwards. See "Lock order" in
``docs/engineering-notes.md``.
"""

import typing as t
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from accounts.utils.email_normalization import normalize_telegram_for_matching
from accounts.validators import normalize_phone_number
from events.models import (
    Blacklist,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
)
from events.service import day_membership_service, name_check
from events.service.ban_rsvps import end_yes_rsvps_on_commit
from events.service.blacklist_fuzzy import get_fuzzy_match_score
from events.service.holder_visibility import is_known_holder
from events.service.waitlist_service import clear_shut_out_from_waitlists_on_commit
from events.utils.blacklist import telegram_username_match, users_matching_entries

logger = structlog.get_logger(__name__)


def _normalize_telegram_username(username: str | None) -> str | None:
    """Normalize telegram username: trim whitespace, remove the @ prefix, lowercase."""
    return normalize_telegram_for_matching(username) if username else None


def _normalize_email(email: str | None) -> str | None:
    """Normalize email by lowercasing."""
    return email.lower().strip() if email else None


def ban_existing_member(user: RevelUser, organization: Organization) -> None:
    """Flip the user's existing membership rows (if any) to BANNED. Never creates one.

    Per-row ``save`` (not a queryset update) so post_save receivers run: permission snapshot invalidation,
    member-register mirror, and the day-membership revoke for an existing member. A day membership granted
    concurrently is swept by the on-commit revoke in :func:`apply_blacklist_consequences`.
    """
    from events.service.organization_service.membership import lock_live_subscriptions  # lazy: circular import

    with transaction.atomic():
        # Lock order: subscription -> member (see "Lock order" in docs/engineering-notes.md).
        lock_live_subscriptions(user.id, organization.id)
        for member in (
            OrganizationMember.objects.select_for_update()
            .filter(organization=organization, user=user)
            .exclude(status=OrganizationMember.MembershipStatus.BANNED)
        ):
            member.status = OrganizationMember.MembershipStatus.BANNED
            member.ban_follows_blacklist = True  # type: ignore[attr-defined]  # read by apply_member_ban
            member.save(update_fields=["status", "updated_at"])
            logger.info(
                "blacklisted_user_membership_status_set_to_banned",
                organization_id=str(organization.id),
                user_id=str(user.id),
            )


def remove_staff_role_on_ban(user_id: UUID, organization: Organization) -> None:
    """Remove the staff role of a banned or blacklisted person (not the owner). Lifting a ban does not restore it."""
    if user_id == organization.owner_id:
        return
    deleted, _ = OrganizationStaff.objects.filter(organization=organization, user_id=user_id).delete()
    if deleted:
        logger.info("blacklisted_user_removed_from_staff", organization_id=str(organization.id), user_id=str(user_id))


def apply_blacklist_consequences(user: RevelUser, organization: Organization) -> None:
    """Apply consequences when a user is blacklisted in an organization.

    This function:
    1. Removes the user from OrganizationStaff (if they are staff)
    2. Sets an existing OrganizationMember to BANNED (never creates one for a non-member)
    3. Revokes their upcoming day memberships
    4. Takes them off the organization's waitlists

    Note: Organization owners cannot be banned from their own organization.

    Args:
        user: The user being blacklisted
        organization: The organization they are blacklisted from
    """
    # Don't ban the organization owner from their own org
    if organization.owner_id == user.id:
        logger.warning(
            "cannot_ban_organization_owner",
            organization_id=str(organization.id),
            user_id=str(user.id),
        )
        return

    remove_staff_role_on_ban(user.pk, organization)

    # A ban never creates a membership row for a non-member (ADR-0020): enforcement reads the blacklist
    # itself. An existing member is flipped to BANNED, and again on commit to catch a membership created
    # concurrently whose blacklist check ran before this entry committed.
    ban_existing_member(user, organization)
    transaction.on_commit(lambda: ban_existing_member(user, organization))

    # No membership row means no post_save ban signal for a non-member, so revoke day memberships directly.
    day_membership_service.revoke_upcoming_for_ban(organization.id, user.id)
    # A day-membership grant that committed concurrently is invisible to the revoke above; sweep again on commit.
    transaction.on_commit(lambda: day_membership_service.revoke_upcoming_for_ban(organization.id, user.id))

    clear_shut_out_from_waitlists_on_commit(organization)

    # A ban must also stop billing: cancel any live subscription (and its Stripe
    # side) so the member isn't charged for access they no longer have.
    from events.service.subscription import lifecycle as subscription_lifecycle  # lazy: avoid cycle

    cancelled = subscription_lifecycle.cancel_subscriptions_for_membership_loss(user, organization)
    if cancelled:
        logger.info(
            "blacklisted_user_subscriptions_cancelled",
            organization_id=str(organization.id),
            user_id=str(user.id),
            count=cancelled,
        )


def _normalize_phone(phone: str | None) -> str | None:
    """Normalize phone number by removing non-numeric chars except + prefix."""
    return normalize_phone_number(phone) if phone else None


def find_user_by_verified_email(email: str | None) -> RevelUser | None:
    """Find the account that owns ``email``: exact (case-insensitive) match on a verified, active, non-guest account.

    Manual blacklist entries link an account only this way: a typed phone number, telegram handle or
    unverified email is something staff supplied, not proof of who holds it.
    """
    if not email:
        return None
    return RevelUser.objects.filter(email__iexact=email, email_verified=True, is_active=True, guest=False).first()


def _apply_consequences_to_matched_holders(entry: Blacklist) -> None:
    """Apply consequences to existing staff/members of the org that the (unlinked) ``entry`` hard-matches.

    A manual entry links an account only by verified email, so a phone, telegram or unverified-email match
    is not linked (no FK, no rows created). Existing staff and members it matches must still lose access.
    Matching is the same as ``check_user_hard_blacklisted``; the owner is exempt.
    """
    organization = entry.organization
    holders = (
        users_matching_entries(Blacklist.objects.filter(pk=entry.pk))
        .filter(
            Exists(OrganizationStaff.objects.filter(organization=organization, user=OuterRef("pk")))
            | Exists(OrganizationMember.objects.filter(organization=organization, user=OuterRef("pk")))
        )
        .exclude(pk=organization.owner_id)
    )
    for holder in holders:
        apply_blacklist_consequences(holder, organization)


def _apply_consequences_to_typed_holders(
    organization: Organization, *, linked_user: RevelUser, phone_number: str | None, telegram_username: str | None
) -> None:
    """Apply consequences to other staff/members of the org whose phone or Telegram handle staff typed.

    For a manual entry that links ``linked_user`` by verified email. Only the typed phone number and Telegram
    username reach other accounts: never the email, and never an identifier copied from a profile (quick mode).
    The linked account gets its consequences through the link itself; the owner is exempt.
    """
    match = Q()
    if phone_number:
        match |= Q(phone_number=phone_number)
    if telegram_username:
        match |= Q(telegram_users__telegram_username__iexact=telegram_username)
    if not match:
        return
    holders = (
        RevelUser.objects.filter(match)
        .filter(
            Exists(OrganizationStaff.objects.filter(organization=organization, user=OuterRef("pk")))
            | Exists(OrganizationMember.objects.filter(organization=organization, user=OuterRef("pk")))
        )
        .exclude(pk__in=[organization.owner_id, linked_user.pk])
        .distinct()
    )
    for holder in holders:
        apply_blacklist_consequences(holder, organization)


def _apply_entry_consequences(
    entry: Blacklist, *, manual_mode: bool, phone_number: str | None, telegram_username: str | None
) -> None:
    """Apply the consequences of a new or newly linked entry to the other accounts it reaches.

    An unlinked entry reaches every staff member and member it hard-matches. A linked entry reaches other
    accounts only through a phone or Telegram handle typed in manual mode (never its email, never a value copied
    from a profile in quick mode). Its own account gets its consequences through the link itself.
    """
    if entry.user is None:
        _apply_consequences_to_matched_holders(entry)
    elif manual_mode:
        _apply_consequences_to_typed_holders(
            entry.organization, linked_user=entry.user, phone_number=phone_number, telegram_username=telegram_username
        )


def lock_organization_for_staff_changes(organization: Organization) -> None:
    """Serialize adding staff and creating a blacklist entry for one organization.

    Both paths call this first, inside their transaction, so that the "is blacklisted" check and the staff
    insert (or the "is staff" check and the entry insert) cannot interleave. The mode is ``FOR NO KEY UPDATE``
    so it does not conflict with the ``FOR KEY SHARE`` that deferred foreign keys take at commit.
    """
    Organization.objects.select_for_update(of=("self",), no_key=True).filter(pk=organization.pk).first()


def _matches_current_staff(
    organization: Organization,
    *,
    user: RevelUser | None,
    email: str | None,
    telegram_username: str | None,
    phone_number: str | None,
) -> bool:
    """Whether an entry with these normalized identifiers would hard-match a current staff member (not the owner).

    Same match as ``users_matching_entries``, evaluated before the entry exists: the linked account, or the
    email (case-insensitive), phone or telegram handle of a staff account.
    """
    q = Q()
    if user:
        q |= Q(user=user)
    if email:
        q |= Q(user__email__iexact=email)
    if phone_number:
        q |= Q(user__phone_number=phone_number)
    if telegram_username:
        q |= Q(user__telegram_users__telegram_username__iexact=telegram_username)
    if not q:
        return False
    return (
        OrganizationStaff.objects.filter(organization=organization)
        .filter(q)
        .exclude(user_id=organization.owner_id)
        .exists()
    )


def refuse_staff_ban_unless_owner(
    organization: Organization,
    banned_by: RevelUser | None,
    *,
    user: RevelUser | None,
    email: str | None = None,
    telegram_username: str | None = None,
    phone_number: str | None = None,
) -> None:
    """Raise 403 when a ban reaches a current staff member and ``banned_by`` is not the organization owner.

    Call it after :func:`lock_organization_for_staff_changes`, so that nobody is made staff meanwhile.
    """
    if (banned_by is None or banned_by.pk != organization.owner_id) and _matches_current_staff(
        organization, user=user, email=email, telegram_username=telegram_username, phone_number=phone_number
    ):
        raise HttpError(403, str(_("Only the organization owner can blacklist a staff member.")))


def _refuse_duplicate_identifiers(
    organization: Organization,
    *,
    email: str | None,
    telegram_username: str | None,
    phone_number: str | None,
    exclude_pk: UUID | None = None,
) -> None:
    """Raise 400 when any entry of the organization already holds one of these normalized identifiers.

    Linked entries count too: the ban matches the identifiers on every entry, and an erased account's
    linked entry keeps them (#1543). The entry ``exclude_pk`` is not checked: it is the entry the caller links.
    """
    existing = Blacklist.objects.filter(organization=organization)
    if exclude_pk:
        existing = existing.exclude(pk=exclude_pk)
    if email and existing.filter(email__iexact=email).exists():
        raise HttpError(400, str(_("An entry with this email already exists.")))
    if telegram_username and existing.filter(telegram_username__iexact=telegram_username).exists():
        raise HttpError(400, str(_("An entry with this Telegram username already exists.")))
    if phone_number and existing.filter(phone_number=phone_number).exists():
        raise HttpError(400, str(_("An entry with this phone number already exists.")))


def _refuse_if_account_already_covered(organization: Organization, user: RevelUser, email: str | None) -> None:
    """Raise 400 when the organization already has an entry for ``user`` or a linked entry that holds its email.

    Only linked rows are read: the entry of the account itself, or the entry of another account (for example
    an erased one) that keeps this email. No hidden profile field of the account is read (ADR-0020).
    """
    existing = Blacklist.objects.filter(organization=organization)
    covered = existing.filter(user=user).exists()
    if not covered and email:
        covered = existing.filter(user__isnull=False, email__iexact=email).exists()
    if covered:
        raise HttpError(400, str(_("This user is already blacklisted.")))


def _lock_link_candidate(organization: Organization, email: str | None) -> Blacklist | None:
    """Lock and return the oldest unlinked entry of the organization that holds ``email``, or ``None``."""
    if not email:
        return None
    return (
        Blacklist.objects.select_for_update(of=("self",))
        .filter(organization=organization, user__isnull=True, email__iexact=email)
        .order_by("created_at", "pk")
        .first()
    )


def _link_candidate_entry(
    organization: Organization,
    user: RevelUser,
    entry: Blacklist,
    *,
    telegram_username: str | None,
    phone_number: str | None,
    reason: str = "",
) -> Blacklist:
    """Link the locked ``entry`` to ``user`` and apply the consequences.

    The typed Telegram username and phone number that the entry does not hold are set on it in the same
    update. A typed value that differs from a value the entry holds is refused (400). The refusal names the
    identifier that conflicts. The ``reason`` is set only when the entry has none. Names are never applied.
    The link is a queryset update, so the ``Blacklist`` post_save receiver does not run. The consequences are
    applied here instead.
    """
    fill: dict[str, str] = {}
    if reason and not entry.reason:
        fill["reason"] = reason
    if telegram_username:
        if not entry.telegram_username:  # None, or an empty string from a raw write
            fill["telegram_username"] = telegram_username
        elif entry.telegram_username.lower() != telegram_username.lower():
            raise HttpError(400, str(_("The existing entry for this email has a different Telegram username.")))
    if phone_number:
        if not entry.phone_number:  # None, or an empty string from a raw write
            fill["phone_number"] = phone_number
        elif entry.phone_number != phone_number:
            raise HttpError(400, str(_("The existing entry for this email has a different phone number.")))
    name_check.queue_auto_link_for_entries(organization, [entry])  # a linked entry matches no other name
    Blacklist.objects.filter(pk=entry.pk).update(user=user, **fill)
    apply_blacklist_consequences(user, organization)
    # A newly typed Telegram username or phone number can reach other people too.
    new_identifiers = fill.keys() - {"reason"}
    end_yes_rsvps_on_commit(organization.pk, **({"entry_id": entry.pk} if new_identifiers else {"user_id": user.pk}))
    entry.refresh_from_db()
    return entry


def lock_open_account(user_id: UUID) -> bool:
    """Lock the account row and tell whether it is still open (not erased, no deletion requested).

    Lock order: this account lock comes before ``lock_organization_for_staff_changes``. It is ``FOR NO KEY
    UPDATE``, so it does not conflict with the ``FOR KEY SHARE`` that a deferred foreign-key check takes.
    Call it inside a transaction.

    Args:
        user_id: The primary key of the account.

    Returns:
        False when the row is gone, erased or has a deletion request; True otherwise.
    """
    state = (
        RevelUser.objects.select_for_update(no_key=True)
        .filter(pk=user_id)
        .values_list("erased_at", "deletion_requested_at")
        .first()
    )
    return state is not None and not any(state)


def _lock_account_to_link(user: RevelUser | None, *, manual_mode: bool, email: str | None = None) -> RevelUser | None:
    """Lock the account that an add links, or drop it when it is closing (see :func:`lock_open_account`).

    Quick mode refuses (400) an account that is closing. Manual mode links no account then: the entry stays
    unlinked with the typed identifiers, as if no verified-email match existed. After the lock, quick mode
    re-reads the fields that the add uses. Manual mode checks that ``email`` still matches the account (verified,
    active, non-guest), and links no account when it does not.
    """
    if user is None:
        return None
    if not lock_open_account(user.pk):
        if not manual_mode:
            raise HttpError(400, str(_("This account is being deleted.")))
        return None
    # The account was read before the lock: re-read what the add uses, so a concurrent change is not lost.
    if not manual_mode:
        user.refresh_from_db(
            fields=["email", "email_verified", "guest", "phone_number", "first_name", "last_name", "preferred_name"]
        )
        return user
    still_matches = RevelUser.objects.filter(
        pk=user.pk, email__iexact=email, email_verified=True, is_active=True, guest=False
    ).exists()
    return user if still_matches else None


@transaction.atomic
def add_to_blacklist(
    organization: Organization,
    created_by: RevelUser,
    *,
    user: RevelUser | None = None,
    email: str | None = None,
    telegram_username: str | None = None,
    phone_number: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    preferred_name: str | None = None,
    reason: str = "",
) -> Blacklist:
    """Add an entry to the organization blacklist.

    Supports two modes:
    1. Quick mode: Provide a user object. The email is always stored; the profile (phone, names, telegram)
       is copied only when the account is a known holder for the organization (ADR-0020).
    2. Manual mode: Provide individual identifiers. An account is linked only by an exact verified-email
       match. An unlinked entry still applies the ban consequences to existing staff and members of the
       organization that it matches by email, phone or telegram (the owner is exempt). An entry that links an
       account applies them also to other staff and members whose typed phone or Telegram handle it holds.

    When an account is resolved (quick mode, or manual mode with a verified-email match), in this order:

    - The request is refused (400) when the organization has an entry for the account, or a linked entry
      of another account (for example an erased one) that holds the account's email. The email counts only
      when the account is not a guest and its email is verified. An unverified email is only the account's claim.
    - In manual mode, the typed Telegram username and phone number are refused (400) when another entry
      holds them. The entry that is linked below is not checked. Identifiers copied from the account
      profile are never checked, so no hidden profile field decides the outcome.
    - A current staff member can be blacklisted only by the organization owner (403).
    - When an unlinked entry of the organization holds the account's (verified) email, the oldest such entry
      is linked to the account and returned. No new row is created. In manual mode, a typed Telegram username
      or phone number that the entry lacks is set on it. A typed value that differs from the entry's value
      is refused (400). The reason given in this call is set only when the entry has no reason. The names
      are not applied to the existing entry.
    - Otherwise a linked entry is created.

    Without a resolved account, every typed identifier is refused (400) when any entry holds it.

    An entry that matches a current staff member (in either mode) removes their staff role, so only the
    organization owner can create it.

    Args:
        organization: The organization to add the blacklist entry to
        created_by: The user creating the blacklist entry
        user: (Quick mode) User to blacklist - all fields populated from user
        email: Email address
        telegram_username: Telegram username (with or without @)
        phone_number: Phone number in E.164 format
        first_name: First name for fuzzy matching
        last_name: Last name for fuzzy matching
        preferred_name: Preferred/nickname for fuzzy matching
        reason: Reason for blacklisting

    Returns:
        The created Blacklist entry, or the existing unlinked entry that was linked to the account

    Raises:
        HttpError: If no identifiers provided or the user or an identifier is already blacklisted (400), or
            if the entry matches a current staff member and ``created_by`` is not the organization owner (403)
    """
    manual_mode = user is None
    if manual_mode:
        # Manual mode - validate we have at least one identifier or name
        has_hard_id = any([email, telegram_username, phone_number])
        has_name = any([first_name, last_name, preferred_name])

        if not has_hard_id and not has_name:
            raise HttpError(
                400,
                str(_("At least one identifier (email, telegram, phone) or name is required.")),
            )

        # Link an account only on an exact verified-email match.
        user = find_user_by_verified_email(email)

    # Account row first (lock order: RevelUser -> Organization -> Blacklist), so a concurrent account deletion
    # cannot leave an entry linked to an erased account.
    user = _lock_account_to_link(user, manual_mode=manual_mode, email=email)

    lock_organization_for_staff_changes(organization)

    if user is not None and not manual_mode:
        # Quick mode - populate from user. The profile is copied only for an account that acted toward the
        # organization; a stranger's entry keeps the email alone (ADR-0020).
        email = user.email
        if is_known_holder(organization, user):
            phone_number = user.phone_number
            first_name = user.first_name
            last_name = user.last_name
            preferred_name = user.preferred_name

            # Get telegram username if connected
            if tg_user := user.telegram_users.first():
                telegram_username = tg_user.telegram_username

    # Normalize identifiers
    email = _normalize_email(email)
    telegram_username = _normalize_telegram_username(telegram_username)
    phone_number = _normalize_phone(phone_number)

    candidate: Blacklist | None = None
    if user is None:
        _refuse_duplicate_identifiers(
            organization, email=email, telegram_username=telegram_username, phone_number=phone_number
        )
    else:
        # Only a verified, non-guest email may cover or link: an unverified email is the account's own claim.
        link_email = email if user.email_verified and not user.guest else None
        candidate = _lock_link_candidate(organization, link_email)
        _refuse_if_account_already_covered(organization, user, link_email)
        if manual_mode:  # typed identifiers only; the email is owned by the checks above and the link below
            _refuse_duplicate_identifiers(
                organization,
                email=None,
                telegram_username=telegram_username,
                phone_number=phone_number,
                exclude_pk=candidate.pk if candidate else None,
            )

    refuse_staff_ban_unless_owner(
        organization,
        created_by,
        user=user,
        email=email,
        telegram_username=telegram_username,
        phone_number=phone_number,
    )

    if user and candidate:
        linked = _link_candidate_entry(
            organization,
            user,
            candidate,
            telegram_username=telegram_username if manual_mode else None,
            phone_number=phone_number if manual_mode else None,
            reason=reason,
        )
        _apply_entry_consequences(
            linked, manual_mode=manual_mode, phone_number=phone_number, telegram_username=telegram_username
        )
        return linked

    entry = Blacklist.objects.create(
        organization=organization,
        user=user,
        email=email,
        telegram_username=telegram_username,
        phone_number=phone_number,
        first_name=first_name,
        last_name=last_name,
        preferred_name=preferred_name,
        reason=reason,
        created_by=created_by,
    )
    _apply_entry_consequences(
        entry, manual_mode=manual_mode, phone_number=phone_number, telegram_username=telegram_username
    )
    return entry


def add_user_to_blacklist(
    organization: Organization,
    user_id: UUID,
    created_by: RevelUser,
    reason: str = "",
) -> Blacklist:
    """Quick method to add a user to blacklist by ID.

    Args:
        organization: The organization
        user_id: The user's UUID to blacklist
        created_by: The user creating the entry
        reason: Reason for blacklisting

    Returns:
        The created Blacklist entry, or the existing unlinked entry that was linked to the account

    Raises:
        HttpError: If the user is not found or is not known to the organization (404), if no identifiers
            are provided or the user or an identifier is already blacklisted (400), or if the entry matches
            a current staff member and ``created_by`` is not the organization owner (403)
    """
    user = RevelUser.objects.filter(id=user_id).first()
    if user is None or not is_known_holder(organization, user):
        raise HttpError(404, str(_("User not found.")))

    return add_to_blacklist(
        organization=organization,
        created_by=created_by,
        user=user,
        reason=reason,
    )


def advance_matched_applications_on_commit(organization: Organization, entries: t.Sequence[Blacklist]) -> None:
    """After the transaction commits, advance the waiting applications of the users that ``entries`` matched.

    Call this inside the transaction that deletes or renames blacklist entries, BEFORE the change (#1855). A
    removed or renamed entry may have held an application back, and staff would otherwise hear about it only
    when the applicant next reads it.

    Only applicants with a PENDING, un-notified application in the organization that an entry matched (hard
    identifier or fuzzy name) are advanced. The match is computed here, before the change, because a fuzzy match
    cannot be found once the entry is gone or renamed; pass the entries with their old names. Other applicants
    are not touched. ``advance_application`` re-runs the gate chain, so a user still held by another entry, a
    whitelist step or a questionnaire gets no notice. The ``staff_notified_at`` marker keeps the notice idempotent.

    Args:
        organization: The organization that owns the entries.
        entries: The entries about to be removed or renamed, with their current (old) values.
    """
    if not entries:
        return
    name_check.queue_auto_link_for_entries(organization, entries)  # register entries that waited (old names)
    applicants = RevelUser.objects.filter(
        Exists(
            OrganizationMembershipRequest.objects.filter(
                organization=organization,
                user=OuterRef("pk"),
                status=OrganizationMembershipRequest.Status.PENDING,
                staff_notified_at__isnull=True,
            )
        )
    )
    hard_matches = users_matching_entries(Blacklist.objects.filter(pk__in=[entry.pk for entry in entries]))
    matched = set(hard_matches.filter(pk__in=applicants.values("pk")).values_list("pk", flat=True))
    fuzzy_entries = [entry for entry in entries if entry.user_id is None]
    if fuzzy_entries:
        matched.update(
            applicant.pk
            for applicant in applicants.exclude(pk__in=matched)
            if any(get_fuzzy_match_score(applicant, entry) is not None for entry in fuzzy_entries)
        )
    if not matched:
        return
    organization_id = organization.pk

    def advance_matched_applicants() -> None:
        # lazy: membership_manager imports models that import this service layer.
        from events.service.membership_manager import advance_pending_applications

        for user in RevelUser.objects.filter(pk__in=matched):
            try:
                advance_pending_applications(user, organization)
            except Exception:
                # One applicant's failure must not cost the others their notice; each advance has its own
                # transaction, so nothing else is left half done.
                logger.exception(
                    "advance_matched_application_failed",
                    organization_id=str(organization_id),
                    user_id=str(user.pk),
                )

    transaction.on_commit(advance_matched_applicants, robust=True)


@transaction.atomic
def remove_from_blacklist(entry: Blacklist) -> None:
    """Remove an entry from the blacklist.

    For each account the entry covered (its linked user, or for an unlinked entry the holders it matched that
    carry a BANNED row) that no other blacklist entry still covers in the organization, the stale ``BANNED``
    membership left over from :func:`apply_blacklist_consequences` is transitioned to ``CANCELLED`` so the
    user regains visibility of the organization. ``CANCELLED`` is used instead of restoring ``ACTIVE`` to avoid
    implicitly re-granting membership privileges that may have pre-existed the ban.

    After the commit, the pending membership applications of the users the entry matched are advanced, so staff
    get their request notice at once (:func:`advance_matched_applications_on_commit`).

    Args:
        entry: The Blacklist entry to remove

    Raises:
        HttpError: 404 if a concurrent change already removed the entry.
    """
    organization = entry.organization
    lock_organization_for_staff_changes(organization)
    if not (locked := Blacklist.objects.select_for_update().filter(pk=entry.pk).first()):
        raise HttpError(404, str(_("This blacklist entry no longer exists.")))
    entry = locked
    # The entry may have banned holders it matched before it was linked to an account (or while unlinked);
    # collect them before the entry is gone, together with its linked user.
    holders = {
        holder.pk: holder
        for holder in (
            users_matching_entries(Blacklist.objects.filter(pk=entry.pk))
            .filter(
                Exists(
                    OrganizationMember.objects.filter(
                        organization=organization,
                        user=OuterRef("pk"),
                        status=OrganizationMember.MembershipStatus.BANNED,
                    )
                )
            )
            .exclude(pk=organization.owner_id)
        )
    }
    if entry.user is not None:
        holders.setdefault(entry.user.pk, entry.user)
    advance_matched_applications_on_commit(organization, [entry])
    entry.delete()

    for holder in holders.values():
        _lift_ban_if_clear(holder, organization)


def _lift_ban_if_clear(user: RevelUser, organization: Organization) -> None:
    """Move the user's BANNED rows to CANCELLED unless another entry still covers them."""
    if check_user_hard_blacklisted(user, organization):
        logger.info(
            "unban_skipped_user_still_hard_blacklisted",
            organization_id=str(organization.id),
            user_id=str(user.id),
        )
        return

    # Per-row save (not a bulk update) so post_save receivers run: permission snapshot
    # invalidation and the member-register mirror.
    banned = list(
        OrganizationMember.objects.filter(
            organization=organization,
            user=user,
            status=OrganizationMember.MembershipStatus.BANNED,
        )
    )
    for banned_member in banned:
        banned_member.status = OrganizationMember.MembershipStatus.CANCELLED
        banned_member.save(update_fields=["status", "updated_at"])

    if banned:
        logger.info(
            "unbanned_user_membership_status_reset_to_cancelled",
            organization_id=str(organization.id),
            user_id=str(user.id),
        )


def update_blacklist_entry(
    entry: Blacklist,
    *,
    reason: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    preferred_name: str | None = None,
) -> Blacklist:
    """Update a blacklist entry.

    Only allows updating reason and name fields.
    Hard identifiers cannot be changed after creation.

    Args:
        entry: The Blacklist entry to update
        reason: New reason (if provided)
        first_name: New first name (if provided)
        last_name: New last name (if provided)
        preferred_name: New preferred name (if provided)

    Returns:
        Updated Blacklist entry

    Raises:
        HttpError: 404 if a concurrent change already removed the entry.
    """
    with transaction.atomic():
        lock_organization_for_staff_changes(entry.organization)
        if not (locked := Blacklist.objects.select_for_update().filter(pk=entry.pk).first()):
            raise HttpError(404, str(_("This blacklist entry no longer exists.")))

        changes = {"reason": reason, "first_name": first_name, "last_name": last_name, "preferred_name": preferred_name}
        update_fields = [field for field, value in changes.items() if value is not None]
        if {"first_name", "last_name", "preferred_name"} & set(update_fields):
            # A name edit can end a fuzzy match and free a waiting application, as a removal can (#1855).
            # Score the old names, so call this before they change.
            advance_matched_applications_on_commit(locked.organization, [locked])
        for field in update_fields:
            setattr(locked, field, changes[field])
        if update_fields:
            locked.save(update_fields=update_fields)

    return locked


def check_user_hard_blacklisted(user: RevelUser, organization: Organization) -> bool:
    """Check if user is hard-blacklisted (FK match or hard identifier match).

    Hard blacklisting means the user is definitively blocked with no recourse.

    Args:
        user: The user to check
        organization: The organization to check against

    Returns:
        True if user is hard-blacklisted, False otherwise
    """
    # Build query for hard matches
    q = Q(user=user)

    # Email match
    if user.email:
        q |= Q(email__iexact=user.email)

    # Phone match
    if user.phone_number:
        q |= Q(phone_number=user.phone_number)

    # Telegram match, ignoring case
    q |= telegram_username_match(user)

    return Blacklist.objects.filter(organization=organization).filter(q).exists()


def is_email_hard_blacklisted(organization: Organization, email: str | None) -> bool:
    """Whether ``email`` (case-insensitive) matches a blacklist entry of the organization. Empty email: False."""
    if not email:
        return False
    return Blacklist.objects.filter(organization=organization, email__iexact=email).exists()


# Re-exported for back-compat with existing service-layer call sites and tests.
# Canonical location is ``events.utils.blacklist`` because model managers must
# not import from ``events.service`` (see CLAUDE.md).
from events.utils.blacklist import get_hard_blacklisted_org_ids as get_hard_blacklisted_org_ids  # noqa: E402


def _link_matching_entries(user: RevelUser, match: Q, *, new_match: bool = True) -> int:
    """Link at most one matching unlinked entry per organization to ``user`` and apply the consequences.

    A user holds one linked entry per organization (``unique_blacklist_user_per_org``). In each organization
    that has matching entries:

    - If the user already has a linked entry there, nothing is linked.
    - Otherwise the oldest matching unlinked entry (``created_at``, then ``pk``) is linked.

    A linked entry no longer fuzzy-matches other people. Unlike a removal or a rename
    (:func:`advance_matched_applications_on_commit`), a link does not advance the applications it frees: this runs
    inside the account insert at registration, so their staff notice comes on the applicant's next read (#1855).

    The other matching entries stay unlinked. They still enforce the ban by identifier.
    The consequences apply in every matched organization, including the ones where nothing was linked, and
    including the ones where the only match is an entry linked to another account (for example an erased one).
    The link is a queryset update, so the ``Blacklist`` post_save signal does not apply them a second time.

    Each matched organization is locked with ``lock_organization_for_staff_changes`` before the link state is
    read, in ascending pk order so that two linkers cannot deadlock. The set of matched organizations is read
    before the locks. An entry that another transaction adds in a new organization at the same moment is
    therefore not linked by this call. Its ban still applies by identifier. Within the locked organizations,
    a concurrent ``add_to_blacklist`` (which takes the same lock) and this link serialize instead of both
    creating a linked entry.

    Args:
        user: The user to link an entry for
        match: Filter that selects the entries that match the user's identifiers
        new_match: False when the entries matched the user before this call. Then a "yes" to an RSVP event stays.

    Returns:
        Number of entries linked
    """
    org_ids = set(Blacklist.objects.filter(match).values_list("organization_id", flat=True))
    if not org_ids:
        return 0

    organizations = list(Organization.objects.filter(id__in=org_ids).order_by("pk"))
    for org in organizations:
        lock_organization_for_staff_changes(org)

    candidates = list(
        Blacklist.objects.select_for_update(of=("self",))
        .filter(user__isnull=True, organization_id__in=org_ids)
        .filter(match)
        .order_by("created_at", "pk")
    )
    already_linked = set(
        Blacklist.objects.filter(user=user, organization_id__in=org_ids).values_list("organization_id", flat=True)
    )
    to_link: dict[UUID, Blacklist] = {}
    for entry in candidates:  # oldest first
        if entry.organization_id not in already_linked:
            to_link.setdefault(entry.organization_id, entry)

    for org in organizations:
        if org.pk in to_link:  # a linked entry matches no other name
            name_check.queue_auto_link_for_entries(org, [to_link[org.pk]])
    linked_count = Blacklist.objects.filter(pk__in=[entry.pk for entry in to_link.values()]).update(user=user)

    for org in organizations:
        apply_blacklist_consequences(user, org)
    # Only a new link starts a ban for this account; the other matched organizations banned it before.
    for organization_id in to_link if new_match else ():
        end_yes_rsvps_on_commit(organization_id, user_id=user.pk)

    return linked_count


@transaction.atomic
def link_blacklist_entries_for_user(user: RevelUser, *, new_match: bool = True) -> int:
    """Link unlinked blacklist entries to a user and apply consequences.

    Called after user registration and email verification to link
    the existing blacklist entries that match the user's identifiers.
    The email matches only when the account is verified and is not a guest. An unverified email is only the
    account's claim. The receiver for a verified email links the email entries later. Telegram always
    matches (Telegram vouches for the handle). A phone number never links, because nothing verifies it.
    Telegram connect uses :func:`link_blacklist_entries_by_telegram` instead.
    At most one entry per organization is linked (see :func:`_link_matching_entries`).
    Also applies blacklist consequences (removes from staff, sets membership to BANNED).

    Args:
        user: The user to link entries for
        new_match: See :func:`_link_matching_entries`

    Returns:
        Number of entries linked
    """
    q = Q()

    # Email match: only a verified, non-guest email
    if user.email and user.email_verified and not user.guest:
        q |= Q(email__iexact=user.email)

    # Telegram match, ignoring case. A phone number never links: nothing verifies it (#1605). The hard-ban
    # check still matches the phone, so enforcement does not change.
    q |= telegram_username_match(user)

    if not q:
        return 0

    return _link_matching_entries(user, q, new_match=new_match)


@transaction.atomic
def link_blacklist_entries_by_telegram(user: RevelUser, telegram_username: str) -> int:
    """Link blacklist entries by telegram username and apply consequences.

    Called when a user connects their telegram account.
    At most one entry per organization is linked (see :func:`_link_matching_entries`).

    Args:
        user: The user to link entries for
        telegram_username: The telegram username being connected

    Returns:
        Number of entries linked
    """
    if not (normalized := _normalize_telegram_username(telegram_username)):
        return 0

    return _link_matching_entries(user, Q(telegram_username__iexact=normalized))
