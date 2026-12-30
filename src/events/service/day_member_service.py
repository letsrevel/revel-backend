"""The person of a ticket that another person will use (#2072).

All writes of the person's data (name, email, code, state) go through here. Lock order: the ticket first, then this row.
"""

import dataclasses
import typing as t
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils.crypto import salted_hmac

from accounts.utils.email_normalization import normalize_email_for_matching
from events.day_member_errors import DayMemberConfirmedError, DayMemberLimitError
from events.models import Ticket, TicketDayMember, TicketDayMemberErasedReason

_TOKEN_SALT = "events.day_member.link"
_DECLINED_SALT = "events.day_member.declined"
_LIMIT_SALT = "events.day_member.limit"
_LIMIT_WINDOW_SECONDS = 24 * 3600
_UNSENT_EMAIL_HOURS = 1  # far longer than all retries of the cancellation email


def make_token(row: TicketDayMember) -> str:
    """The signed token of the person's link. It has no expiry. Make it while the row still has the address.

    It carries the keyed hash of the address, so that a deletion also counts after a cancellation removed the
    address here. The hash is stored only when the person deletes their data.
    """
    return signing.dumps([str(row.pk), _declined_hash(row.ticket.event_id, row.email)], salt=_TOKEN_SALT)


def _load_token(token: str) -> tuple[UUID, str] | None:
    try:
        row_id, declined_hash = signing.loads(token, salt=_TOKEN_SALT)
        return UUID(row_id), str(declined_hash)
    except signing.BadSignature, ValueError, TypeError, AttributeError:
        return None


def resolve_token(token: str) -> TicketDayMember | None:
    """The row of a link token.

    Args:
        token: The token of the link, as received.

    Returns:
        The row, also when it is erased or its ticket is cancelled. None when the token is not valid,
        or the ticket is gone.
    """
    loaded = _load_token(token)
    if loaded is None:
        return None
    return TicketDayMember.objects.select_related("ticket__event").filter(pk=loaded[0]).first()


def _declined_hash(event_id: UUID, email: str) -> str:
    """Keyed hash of an address that deleted its data.

    It is kept to respect the deletion (the same buyer cannot enter the address again for the event) and it
    goes with the clean-up after the event.
    """
    value = f"{event_id}:{normalize_email_for_matching(email)}"  # a "+tag" is the same mailbox
    return salted_hmac(_DECLINED_SALT, value, algorithm="sha256").hexdigest()


def is_declined(buyer_id: UUID, event_id: UUID, email: str) -> bool:
    """Whether this address deleted its data from a ticket of this buyer for this event."""
    return TicketDayMember.objects.filter(
        ticket__user_id=buyer_id,
        ticket__event_id=event_id,
        declined_email_hashes__contains=[_declined_hash(event_id, email)],
    ).exists()


def add_person(ticket: Ticket, full_name: str, email: str) -> TicketDayMember:
    """Store the person of a new ticket. The person of a ticket never changes.

    The caller validates the name and the address and runs the checkout rules (``day_member_rules.check_persons``).
    The 24 h limits are counted when the email is queued.

    Args:
        ticket: The new ticket.
        full_name: The cleaned name.
        email: The email address.

    Returns:
        The row, in state ``waiting``.
    """
    return TicketDayMember.objects.create(ticket=ticket, full_name=full_name, email=email, code=uuid4())


def erase(row: TicketDayMember, reason: TicketDayMemberErasedReason) -> None:
    """Remove the person's data from a row. ``confirm`` is the only other place that blanks it.

    The caller must hold the row locks of the ticket and of the row. An erased row stays as it is.

    Args:
        row: The locked row.
        reason: Why. ``PERSON`` also blocks the address for this buyer and event.

    Raises:
        DayMemberConfirmedError: The person checked in.
    """
    if row.state == TicketDayMember.State.CONFIRMED:
        raise DayMemberConfirmedError()
    if row.state == TicketDayMember.State.ERASED:
        return
    if reason == TicketDayMember.ErasedReason.PERSON:
        declined = _declined_hash(row.ticket.event_id, row.email)
        row.declined_email_hashes = [*row.declined_email_hashes, declined]
    row.full_name = ""
    row.email = ""
    row.code = None
    row.state = TicketDayMember.State.ERASED
    row.erased_reason = reason
    row.save(
        update_fields=[
            "full_name",
            "email",
            "code",
            "state",
            "erased_reason",
            "declined_email_hashes",
            "updated_at",
        ]
    )


def cancel(row: TicketDayMember) -> bool:
    """The ticket or the event is cancelled: end the person's code and settle their data.

    A person who got the ticket email keeps name and address (state ``cancelled``) until the cancellation email
    is sent; it is queued for after the commit. Nobody else gets an email: their data goes at once.

    The caller must hold the row locks of the ticket and of the row. A row that does not wait stays as it is.

    Args:
        row: The locked row.

    Returns:
        Whether an email is due.
    """
    if row.state != TicketDayMember.State.WAITING:
        return False
    if row.emailed_at is None:
        erase(row, TicketDayMember.ErasedReason.CANCELLED)
        return False
    row.state = TicketDayMember.State.CANCELLED
    row.code = None
    row.save(update_fields=["state", "code", "updated_at"])
    _queue_cancellation_email(row.pk)
    return True


def _queue_cancellation_email(row_id: UUID) -> None:
    def dispatch() -> None:
        from events.tasks.day_member_cancellation import send_day_member_cancelled_email  # noqa: PLC0415  (cycle)

        send_day_member_cancelled_email.delay(str(row_id))

    # A lost dispatch loses the email only: the hourly clean-up erases the data.
    transaction.on_commit(dispatch, robust=True)


def confirm(row: TicketDayMember) -> None:
    """The person checked in: the register has the only copy of their data now.

    The caller must hold the row locks of the ticket and of the row, and has checked that the person waits.

    Args:
        row: The locked row.
    """
    row.full_name = ""
    row.email = ""
    row.state = TicketDayMember.State.CONFIRMED  # the code stays: a second scan says "already checked in"
    row.save(update_fields=["full_name", "email", "state", "updated_at"])


@transaction.atomic
def erase_by_token(token: str) -> TicketDayMember | None:
    """The person deletes their data with the link.

    Args:
        token: The token of the link.

    Returns:
        The erased row (also when it was erased before), or None when the token is not valid.

    Raises:
        DayMemberConfirmedError: The person checked in.
    """
    loaded = _load_token(token)
    found = resolve_token(token)
    if loaded is None or found is None:
        return None
    # A check-in locks the ticket first, so the two cannot cross.
    list(Ticket.objects.select_for_update().filter(pk=found.ticket_id).values_list("pk", flat=True))
    row = TicketDayMember.objects.select_for_update().filter(pk=found.pk).first()
    if row is None:
        return None
    if row.state == TicketDayMember.State.ERASED and row.erased_reason == TicketDayMember.ErasedReason.CANCELLED:
        # The cancellation removed the address first. The buyer must still not enter it again.
        if loaded[1] not in row.declined_email_hashes:
            row.declined_email_hashes = [*row.declined_email_hashes, loaded[1]]
            row.save(update_fields=["declined_email_hashes", "updated_at"])
        return row
    erase(row, TicketDayMember.ErasedReason.PERSON)
    return row


# --- Abuse limits ---


def _buyer_key(buyer_id: UUID) -> str:
    return f"day-member-buyer:{buyer_id}"


def _email_key(email: str) -> str:
    # A keyed hash: no address in the cache.
    digest = salted_hmac(_LIMIT_SALT, normalize_email_for_matching(email), algorithm="sha256").hexdigest()
    return f"day-member-email:{digest}"


def assert_within_limits(buyer_id: UUID, emails: t.Sequence[str]) -> None:
    """Check the 24 h limits for the persons of one purchase. Reads only.

    Args:
        buyer_id: The buyer.
        emails: One address for each person.

    Raises:
        DayMemberLimitError: The buyer or one address would be over its limit.
    """
    # ponytail: check and charge are separate, so parallel checkouts can pass the limit by one cart.
    # A reserve-and-give-back counter (see invite_budget) is the upgrade path.
    if (cache.get(_buyer_key(buyer_id)) or 0) + len(emails) > settings.DAY_MEMBER_MAX_PERSONS_PER_BUYER_DAILY:
        raise DayMemberLimitError()
    for key, count in Counter(_email_key(email) for email in emails).items():
        if (cache.get(key) or 0) + count > settings.DAY_MEMBER_MAX_EMAILS_PER_ADDRESS_DAILY:
            raise DayMemberLimitError()


def charge(buyer_id: UUID, email: str) -> None:
    """Count one person of a buyer and one email to an address. It never refuses."""
    # The window starts at the first count, and the TTL ends it.
    for key in (_buyer_key(buyer_id), _email_key(email)):
        cache.add(key, 0, timeout=_LIMIT_WINDOW_SECONDS)
        try:
            cache.incr(key)
        except ValueError:  # expired between add() and incr()
            cache.add(key, 1, timeout=_LIMIT_WINDOW_SECONDS)


# --- Clean-up ---


def retention_start(ticket: Ticket) -> datetime:
    """When the promised time of the deletion starts: the event end, or the end of the check-in if that is later."""
    return max(ticket.event.end, ticket.tier.effective_check_in_window()[1])


@dataclasses.dataclass(frozen=True, slots=True)
class _Cutoff:
    at: datetime  # what ended before this is due
    unsent_before: datetime  # a cancelled row that changed before this lost its email
    ignore_retention: bool

    def is_over(self, ticket: Ticket) -> bool:
        """Whether both the event and the check-in of the tier ended long enough ago."""
        if self.ignore_retention:
            return True
        return retention_start(ticket) < self.at

    def is_unsent(self, row: TicketDayMember) -> bool:
        """Whether the cancellation email of a row had its time."""
        return self.ignore_retention or row.updated_at < self.unsent_before


def _erase_one_if_due(row_id: UUID, ticket_id: UUID, cutoff: _Cutoff) -> bool:
    """Lock one ticket and its row, decide again, and remove what is due. Returns whether the row changed."""
    with transaction.atomic():
        locked = Ticket.objects.select_for_update(skip_locked=True).filter(pk=ticket_id)
        if not list(locked.values_list("pk", flat=True)):
            return False  # busy (a check-in or a change): the next run takes it
        row = (
            TicketDayMember.objects.select_for_update(of=("self",))
            .select_related("ticket__event", "ticket__tier__event__city")
            .filter(pk=row_id)
            .first()
        )
        if row is None:
            return False
        over = cutoff.is_over(row.ticket)
        changed = False
        if row.state == TicketDayMember.State.WAITING:
            if row.ticket.status == Ticket.TicketStatus.CANCELLED:
                erase(row, TicketDayMember.ErasedReason.CANCELLED)
                changed = True
            elif over:
                erase(row, TicketDayMember.ErasedReason.EVENT_OVER)
                changed = True
        elif row.state == TicketDayMember.State.CANCELLED and cutoff.is_unsent(row):
            erase(row, TicketDayMember.ErasedReason.CANCELLED)  # never sends
            changed = True
        if over and row.declined_email_hashes:
            row.declined_email_hashes = []
            row.save(update_fields=["declined_email_hashes", "updated_at"])
            changed = True
        return changed


def erase_due(now: datetime, event_id: UUID | None = None, ignore_retention: bool = False) -> list[UUID]:
    """Delete the data of persons who did not check in, after the event.

    A row is due ``DAY_MEMBER_RETENTION_MARGIN_HOURS`` before the promised time, so that an hourly run keeps
    the promise, but never before the event is over. The time comes from the live event and tier at each run, so
    changed dates move it. A row of a cancelled ticket loses its data at once. A row in state ``cancelled`` (the
    cancellation email is due) loses it after ``_UNSENT_EMAIL_HOURS``; this never sends. A confirmed row only loses
    its hashes of declined addresses.

    Args:
        now: The time of the run.
        event_id: Only the tickets of this event.
        ignore_retention: Treat each event as over (for end-to-end tests).

    Returns:
        The ids of the changed rows.
    """
    hours = max(0, settings.DAY_MEMBER_RETENTION_HOURS - settings.DAY_MEMBER_RETENTION_MARGIN_HOURS)
    cutoff = _Cutoff(now - timedelta(hours=hours), now - timedelta(hours=_UNSENT_EMAIL_HOURS), ignore_retention)
    unsent = Q(state=TicketDayMember.State.CANCELLED)
    candidates = TicketDayMember.objects.filter(
        Q(state=TicketDayMember.State.WAITING) | unsent | ~Q(declined_email_hashes=[])
    )
    if event_id is not None:
        candidates = candidates.filter(ticket__event_id=event_id)
    if not ignore_retention:
        candidates = candidates.filter(
            Q(ticket__status=Ticket.TicketStatus.CANCELLED)
            | Q(ticket__event__end__lt=cutoff.at)
            | (unsent & Q(updated_at__lt=cutoff.unsent_before))
        )
    return [
        row_id
        for row_id, ticket_id in list(candidates.order_by("pk").values_list("pk", "ticket_id"))
        if _erase_one_if_due(row_id, ticket_id, cutoff)
    ]
