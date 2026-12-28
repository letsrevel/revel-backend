"""Celery tasks for blacklist entries."""

import structlog
from celery import Task, shared_task
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef

from accounts.models import RevelUser
from events.models import Blacklist
from events.service.blacklist_service import link_blacklist_entries_for_user

logger = structlog.get_logger(__name__)


RECOVERY_CHUNK_SIZE = 500


def link_after_verification(user_id: str, *, new_match: bool = True) -> int:
    """Link the blacklist entries that match an account, unless the account is gone, erased or being deleted.

    It locks the account row first (``FOR NO KEY UPDATE``, the order the account deletion uses), so an erasure
    that keeps the entries as unlinked entries cannot commit between this check and the link.

    Args:
        user_id: The account.
        new_match: False when the entries matched the account before. Then a "yes" to an RSVP event stays.

    Returns:
        The number of entries linked.
    """
    with transaction.atomic():
        user = (
            RevelUser.objects.select_for_update(no_key=True)
            .filter(pk=user_id, is_active=True, erased_at__isnull=True, deletion_requested_at__isnull=True)
            .first()
        )
        if user is None:
            return 0
        linked_count = link_blacklist_entries_for_user(user, new_match=new_match)
        if linked_count:
            logger.info("blacklist_entries_linked", user_id=user_id, count=linked_count)
        return linked_count


@shared_task(
    name="events.link_blacklist_entries_for_user",
    bind=True,
    autoretry_for=(DatabaseError,),
    retry_backoff=30,
    retry_backoff_max=600,
    max_retries=5,
)
def link_blacklist_entries_for_user_task(self: Task, user_id: str) -> None:  # type: ignore[type-arg]
    """Link the blacklist entries that match an account after an email verification, and apply the consequences.

    It runs outside the verifying transaction, which holds the account row ``FOR UPDATE``. A database error (a lock
    or statement timeout) is retried. Until the link runs, the ban applies at every blacklist check, because
    enforcement matches the email on every entry; the staff removal waits for the task (normally seconds).
    """
    try:
        link_after_verification(user_id)
    except DatabaseError:
        if self.request.retries >= (self.max_retries or 0):
            logger.error("blacklist_link_after_verification_failed", user_id=user_id)
        raise


def _recovery_candidate_ids(after: str | None, limit: int) -> list[str]:
    """Ids of the accounts that hold a missed blacklist link, in pk order, after the id ``after``.

    A candidate is a verified, active, non-guest account that is not erased and not waiting for deletion. An
    unlinked entry matches its email (ignoring case) in an organization where the account has no linked entry.
    """
    # ponytail: this query scans the active verified users with a case-insensitive email match that no index
    # serves. That is fine for a 15-minute background sweep. If the sweep shows up as slow, add a functional
    # index on Upper(email), or start from the unlinked entries instead.
    linked_in_org = Blacklist.objects.filter(user=OuterRef(OuterRef("pk")), organization=OuterRef("organization"))
    unlinked_match = Blacklist.objects.filter(user__isnull=True, email__iexact=OuterRef("email")).filter(
        ~Exists(linked_in_org)
    )
    candidates = (
        RevelUser.objects.filter(
            is_active=True,
            guest=False,
            email_verified=True,
            erased_at__isnull=True,
            deletion_requested_at__isnull=True,
        )
        .exclude(email="")
        .filter(Exists(unlinked_match))
    )
    if after is not None:
        candidates = candidates.filter(pk__gt=after)
    return [str(pk) for pk in candidates.order_by("pk").values_list("pk", flat=True)[:limit]]


@shared_task(name="events.recover_blacklist_links")
def recover_blacklist_links() -> dict[str, int]:
    """Link the blacklist entries of verified accounts that the verification link missed (#1622).

    The verification receiver dispatches the link task after commit. If the broker is down and the inline
    fallback fails too, the link and its consequences (staff removal, BANNED membership) are lost, while the ban
    still applies by email. This sweep finds such accounts again and links them through
    ``link_blacklist_entries_for_user``, so the same rules and locks apply.

    Candidate ids are read in pk-ordered chunks (keyset pagination, no server-side cursor, because of PgBouncer).

    Returns:
        Counts only: ``candidates``, ``linked`` (accounts with at least one entry linked) and ``failed``.
    """
    candidates = linked = failed = 0
    last: str | None = None
    while ids := _recovery_candidate_ids(last, RECOVERY_CHUNK_SIZE):
        last = ids[-1]
        for user_id in ids:
            candidates += 1
            try:
                # Each account loads fresh and re-checks under its row lock; one failure must not stop the sweep.
                # An entry ends the "yes" of the people it matches when it is added, so this link does not.
                if link_after_verification(user_id, new_match=False):
                    linked += 1
            except Exception:  # a sweep: the per-account catch is deliberate, the next run retries it
                logger.exception("blacklist_link_recovery_failed", user_id=user_id)
                failed += 1
    logger.info("blacklist_link_recovery_done", candidates=candidates, linked=linked, failed=failed)
    return {"candidates": candidates, "linked": linked, "failed": failed}
