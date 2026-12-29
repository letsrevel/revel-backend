"""The person of a ticket that another person will use (#2072).

All writes of ``TicketDayMember`` data go through here. Lock order: the ticket first, then this row.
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
from events.day_member_errors import DayMemberConfirmedError, DayMemberDeclinedError, DayMemberLimitError
from events.models import Ticket, TicketDayMember, TicketDayMemberErasedReason

_TOKEN_SALT = "events.day_member.link"
_DECLINED_SALT = "events.day_member.declined"
_LIMIT_SALT = "events.day_member.limit"
_LIMIT_WINDOW_SECONDS = 24 * 3600


def make_token(row: TicketDayMember) -> str:
    """The signed token of the person's link. It has no expiry; a new person ends it."""
    return signing.dumps([str(row.pk), row.generation], salt=_TOKEN_SALT)


def resolve_token(token: str) -> TicketDayMember | None:
    """The row of a link token.

    Args:
        token: The token of the link, as received.

    Returns:
        The row, also when it is erased or its ticket is cancelled. None when the token is not valid,
        another person was entered, or the ticket is gone.
    """
    try:
        row_id, generation = signing.loads(token, salt=_TOKEN_SALT)
    except signing.BadSignature, ValueError:
        return None
    return TicketDayMember.objects.select_related("ticket__event").filter(pk=row_id, generation=generation).first()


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


def set_person(ticket: Ticket, full_name: str, email: str) -> tuple[TicketDayMember, bool]:
    """Enter the person of a ticket, or replace them. A new person gets a new code and a new link.

    The same name with the same email address (in any case) changes nothing and counts no change.

    The caller must hold the row lock of the ticket. The caller also validates the name and the email, runs
    the checkout rules (``day_member_rules.check_persons``). The 24 h limits are counted when the email is queued.

    Args:
        ticket: The locked ticket.
        full_name: The cleaned name.
        email: The email address.

    Returns:
        The row, in state ``waiting``, and whether the person changed. Send an email only then.

    Raises:
        DayMemberDeclinedError: The address deleted its data.
        DayMemberConfirmedError: The person checked in.
        DayMemberLimitError: The ticket has no changes left.
    """
    row = TicketDayMember.objects.select_for_update().filter(ticket=ticket).first()
    if row is not None:
        if row.state == TicketDayMember.State.CONFIRMED:
            raise DayMemberConfirmedError()
        # An erased row has no name and no address, so it never matches.
        if row.full_name == full_name and row.email.casefold() == email.casefold():
            return row, False
        if row.changes >= settings.DAY_MEMBER_MAX_CHANGES_PER_TICKET:
            raise DayMemberLimitError()
    if is_declined(ticket.user_id, ticket.event_id, email):
        raise DayMemberDeclinedError()
    if row is None:
        row = TicketDayMember(ticket=ticket)
    else:
        row.generation += 1
        row.changes += 1
    row.full_name = full_name
    row.email = email
    row.code = uuid4()
    row.state = TicketDayMember.State.WAITING
    row.erased_reason = ""
    row.shown_texts = []
    row.emailed_at = None
    row.email_failed_at = None
    row.save()
    return row, True


def erase(row: TicketDayMember, reason: TicketDayMemberErasedReason) -> None:
    """Remove the person's data from a row. This is the only place that does it.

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
    found = resolve_token(token)
    if found is None:
        return None
    # A check-in locks the ticket first, so the two cannot cross.
    list(Ticket.objects.select_for_update().filter(pk=found.ticket_id).values_list("pk", flat=True))
    row = TicketDayMember.objects.select_for_update().filter(pk=found.pk, generation=found.generation).first()
    if row is None:
        return None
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
    """Check the 24 h limits for the persons of one purchase or change. Reads only.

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


@dataclasses.dataclass(frozen=True, slots=True)
class _Cutoff:
    at: datetime  # what ended before this is due
    ignore_retention: bool

    def is_over(self, ticket: Ticket) -> bool:
        """Whether both the event and the check-in of the tier ended long enough ago."""
        if self.ignore_retention:
            return True
        closes_at = ticket.tier.effective_check_in_window()[1]
        return max(ticket.event.end, closes_at) < self.at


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
        if over and row.declined_email_hashes:
            row.declined_email_hashes = []
            row.save(update_fields=["declined_email_hashes", "updated_at"])
            changed = True
        return changed


def erase_due(now: datetime, event_id: UUID | None = None, ignore_retention: bool = False) -> list[UUID]:
    """Delete the data of persons who did not check in, after the event.

    A row is due ``DAY_MEMBER_RETENTION_MARGIN_HOURS`` before the promised time, so that an hourly run keeps
    the promise. The time comes from the live event and tier at each run, so changed dates move it. A row of a cancelled
    ticket loses its data at once. A confirmed row only loses its hashes of declined addresses.

    Args:
        now: The time of the run.
        event_id: Only the tickets of this event.
        ignore_retention: Treat each event as over (for end-to-end tests).

    Returns:
        The ids of the changed rows.
    """
    hours = settings.DAY_MEMBER_RETENTION_HOURS - settings.DAY_MEMBER_RETENTION_MARGIN_HOURS
    cutoff = _Cutoff(now - timedelta(hours=hours), ignore_retention)
    candidates = TicketDayMember.objects.filter(Q(state=TicketDayMember.State.WAITING) | ~Q(declined_email_hashes=[]))
    if event_id is not None:
        candidates = candidates.filter(ticket__event_id=event_id)
    if not ignore_retention:
        candidates = candidates.filter(
            Q(ticket__status=Ticket.TicketStatus.CANCELLED) | Q(ticket__event__end__lt=cutoff.at)
        )
    return [
        row_id
        for row_id, ticket_id in list(candidates.order_by("pk").values_list("pk", "ticket_id"))
        if _erase_one_if_due(row_id, ticket_id, cutoff)
    ]
