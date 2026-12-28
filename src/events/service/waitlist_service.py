"""Advanced waitlist processing.

See docs/superpowers/specs/2026-05-19-advanced-waitlist-design.md for the
full design. This module is the single entrypoint for offer-batch creation.
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import random
import typing as t
import uuid

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from common.utils import on_commit_independent
from events.models import Event, EventRSVP, EventWaitList, Organization, Ticket, WaitlistOffer
from events.utils.visibility import shut_out_user_ids
from events.utils.waitlist import able_to_attend, in_turn_order


@dataclasses.dataclass(frozen=True)
class ProcessResult:
    """Outcome of a process_waitlist_for_event call."""

    status: t.Literal[
        "event_deleted",
        "disabled",
        "no_spots",
        "no_eligible_users",
        "cutoff_already_processed",
        "ok",
    ]
    offers_created: int = 0
    batch_id: uuid.UUID | None = None
    is_cutoff_batch: bool = False

    def as_dict(self) -> dict[str, t.Any]:
        """Return a JSON-serializable representation of the result."""
        return {
            "status": self.status,
            "offers_created": self.offers_created,
            "batch_id": str(self.batch_id) if self.batch_id else None,
            "is_cutoff_batch": self.is_cutoff_batch,
        }


@transaction.atomic
def process_waitlist_for_event(event_id: uuid.UUID) -> ProcessResult:
    """Create the next batch of waitlist offers for an event.

    Idempotent: concurrent invocations serialize on the Event row lock and the
    second invocation typically finds no_spots.

    Only people who can still attend are selected (``able_to_attend``). A pending offer of
    somebody who no longer can is withdrawn first, so it holds no place. Entries of people shut out of the
    organization are deleted, in case the cleanup of the ban did not run.

    Args:
        event_id: UUID of the event to process.

    Returns:
        ProcessResult describing what happened.
    """
    event = Event.objects.select_for_update().filter(pk=event_id).first()
    if event is None:
        # Enqueued from a post_delete receiver cascaded by event.delete() (#937)
        return ProcessResult(status="event_deleted")
    if not event.waitlist_open or event.waitlist_time_window is None:
        return ProcessResult(status="disabled")

    now = timezone.now()
    _withdraw_unusable_offers(event)
    _delete_shut_out_entries(event)
    # A cancel does not close the waitlist, so the status is checked here. An un-cancel runs this again.
    if event.status == Event.EventStatus.CANCELLED:
        return ProcessResult(status="disabled")
    # The Event row lock above serializes concurrent processing; we don't need
    # to additionally lock the offer rows here for the count.
    # Cutoff-batch offers do NOT reserve capacity — they compete first-come-first-served
    # against any remaining real seats, so they must be excluded from this count.
    pending_count = WaitlistOffer.objects.filter(
        event=event,
        status=WaitlistOffer.WaitlistOfferStatus.PENDING,
        expires_at__gt=now,
        is_cutoff_batch=False,
    ).count()
    available = event.effective_capacity - event.attendee_count - pending_count
    if available <= 0:
        return ProcessResult(status="no_spots")

    past_cutoff = event.waitlist_cutoff_date is not None and now >= event.waitlist_cutoff_date
    if past_cutoff and WaitlistOffer.objects.filter(event=event, is_cutoff_batch=True).exists():
        return ProcessResult(status="cutoff_already_processed")

    # Exclude users who have either a PENDING offer (already holding a seat) or a
    # REVOKED offer (admin explicitly skipped them — only a reactivate or a manual
    # create should bring them back). EXPIRED stays eligible: that's the normal
    # batch-timeout lifecycle and users should rotate back into selection, after the
    # people who had no turn yet (in_turn_order).
    waitlist_qs = in_turn_order(
        able_to_attend(EventWaitList.objects.filter(event=event), event)
        .exclude(
            # One subquery: two conditions across the relation could match two different offers.
            Exists(
                WaitlistOffer.objects.filter(
                    event=event,
                    user_id=OuterRef("user_id"),
                    status__in=[WaitlistOffer.WaitlistOfferStatus.PENDING, WaitlistOffer.WaitlistOfferStatus.REVOKED],
                )
            )
        )
        .select_related("user"),
        event,
    )

    if past_cutoff:
        selected = [w.user for w in waitlist_qs]
        expires_at = event.start
        is_cutoff = True
    elif event.waitlist_batch_size == 0:
        selected = [w.user for w in waitlist_qs[:available]]
        expires_at = now + event.waitlist_time_window
        is_cutoff = False
    else:
        batch_count = min(event.waitlist_batch_size, available)
        if event.waitlist_lottery_mode:
            selected = [w.user for w in _draw(list(waitlist_qs), batch_count)]
        else:
            selected = [w.user for w in waitlist_qs[:batch_count]]
        expires_at = now + event.waitlist_time_window
        is_cutoff = False

    if not selected:
        return ProcessResult(status="no_eligible_users")

    batch_id = uuid.uuid4()
    offers = WaitlistOffer.objects.bulk_create(
        [
            WaitlistOffer(
                event=event,
                user=u,
                expires_at=expires_at,
                batch_id=batch_id,
                is_cutoff_batch=is_cutoff,
            )
            for u in selected
        ]
    )

    _dispatch_offer_notifications([o.id for o in offers])

    return ProcessResult(
        status="ok",
        offers_created=len(offers),
        batch_id=batch_id,
        is_cutoff_batch=is_cutoff,
    )


def _draw(pool: list[EventWaitList], count: int) -> list[EventWaitList]:
    """Draw up to ``count`` entries at random: first from the people without an ended offer, then from the others."""
    drawn: list[EventWaitList] = []
    for had_a_turn in (False, True):
        group = [entry for entry in pool if (entry.last_offer_ended is not None) is had_a_turn]  # type: ignore[attr-defined]
        drawn += random.sample(group, min(count - len(drawn), len(group)))
    return drawn


def _withdraw_unusable_offers(event: Event) -> None:
    """Expire the PENDING offers of people who can no longer attend. The caller holds the Event row lock.

    EXPIRED, not REVOKED: a person who can attend again later is selected again.
    """
    pending = WaitlistOffer.objects.filter(event=event, status=WaitlistOffer.WaitlistOfferStatus.PENDING)
    if not (pending_ids := set(pending.values_list("pk", flat=True))):
        return
    unusable = pending_ids - set(able_to_attend(pending, event).values_list("pk", flat=True))
    if unusable:
        pending.filter(pk__in=unusable).update(status=WaitlistOffer.WaitlistOfferStatus.EXPIRED)


def _delete_shut_out_entries(event: Event) -> None:
    """Delete the entries of people shut out of the organization. The caller holds the Event row lock.

    Their PENDING offers expire first, because the post_delete receiver of an entry sets a PENDING offer to REVOKED:
    a ban can commit after :func:`_withdraw_unusable_offers` read who can attend. A person whose
    membership ended keeps their entry. The receiver costs one query for each deleted entry; there are none when the
    cleanup of the ban ran.
    """
    entries = EventWaitList.objects.filter(event=event)
    if shut_out := shut_out_user_ids(event.organization, entries.order_by().values("user_id")):
        WaitlistOffer.objects.filter(
            event=event, user_id__in=shut_out, status=WaitlistOffer.WaitlistOfferStatus.PENDING
        ).update(status=WaitlistOffer.WaitlistOfferStatus.EXPIRED)
        entries.filter(user_id__in=shut_out).delete()


def clear_shut_out_from_waitlists_on_commit(organization: Organization) -> None:
    """After commit, take the people shut out of the organization off all its waitlists.

    Call it in the transaction that bans or blacklists somebody. It runs after commit, in its own transaction,
    because it locks Event rows, which come before the member and register rows in the lock order
    (docs/engineering-notes.md). A failure is logged; the next run of each event with an active
    waitlist does the same for that event.
    """
    on_commit_independent(
        functools.partial(_clear_shut_out_from_waitlists, organization),
        "waitlist_shut_out_removal_failed",
        organization_id=str(organization.pk),
    )


@transaction.atomic
def _clear_shut_out_from_waitlists(organization: Organization) -> None:
    """Expire the pending offers and delete the entries of shut-out people, then offer the freed places again."""
    entries = EventWaitList.objects.filter(event__organization=organization)
    pending = WaitlistOffer.objects.filter(
        event__organization=organization, status=WaitlistOffer.WaitlistOfferStatus.PENDING
    )
    shut_out = shut_out_user_ids(organization, entries.values("user_id")) | shut_out_user_ids(
        organization, pending.order_by().values("user_id")
    )
    if not shut_out:
        return
    entries, pending = entries.filter(user_id__in=shut_out), pending.filter(user_id__in=shut_out)
    event_ids = {*entries.values_list("event_id", flat=True), *pending.values_list("event_id", flat=True)}
    # Event before offer, as in every other offer writer. A run that selected one of these people before the ban
    # committed holds this lock, so its offers are visible below.
    list(
        Event.objects.select_for_update(of=("self",))
        .filter(pk__in=event_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    # Read again under the locks: a person whose ban was lifted meanwhile may have joined again.
    shut_out = shut_out_user_ids(organization, shut_out)
    entries, pending = entries.filter(user_id__in=shut_out), pending.filter(user_id__in=shut_out)
    freed = set(pending.filter(event_id__in=event_ids).values_list("event_id", flat=True))
    # Expired before the delete: the post_delete receiver of an entry would set REVOKED, which keeps the person out
    # of later batches after the ban is lifted.
    pending.filter(event_id__in=event_ids).update(status=WaitlistOffer.WaitlistOfferStatus.EXPIRED)
    entries.filter(event_id__in=event_ids).delete()
    for event_id in sorted(freed):
        enqueue_waitlist_processing(event_id)


def _refuse_unable_to_attend(event: Event, user_id: uuid.UUID) -> None:
    """Refuse a staff-made offer for a person who cannot use it: the next run would withdraw it.

    The caller holds the Event row lock. The person is on the waitlist or already has an offer.
    """
    from events.service.event_manager.enums import Reasons  # lazy: event_manager imports this module

    if shut_out_user_ids(event.organization, [user_id]):
        raise HttpError(400, str(_("This person is banned by the organization.")))
    entries = EventWaitList.objects.filter(event=event, user_id=user_id)
    offers = WaitlistOffer.objects.filter(event=event, user_id=user_id)
    if able_to_attend(entries, event).exists() or able_to_attend(offers, event).exists():
        return
    reason = Reasons.REQUIRES_INVITATION if event.event_type == Event.EventType.PRIVATE else Reasons.MEMBERS_ONLY
    raise HttpError(400, str(_(reason)))


def _count_attendees_and_pending(event: Event, *, count_tickets: bool | None = None) -> tuple[int, int]:
    """Return (attendee_count, capacity-reserving pending offer count) for an event.

    Mirrors the counting logic used by ``process_waitlist_for_event`` and
    ``_assert_capacity``: cutoff-batch offers do NOT count toward reserved
    capacity, and cancelled tickets / non-YES RSVPs are excluded.

    Args:
        event: The event to count for.
        count_tickets: Count tickets (True) or YES RSVPs (False). Defaults to
            ``event.requires_ticket``.
    """
    now = timezone.now()
    if event.requires_ticket if count_tickets is None else count_tickets:
        attendee_count = Ticket.objects.filter(event=event).exclude(status=Ticket.TicketStatus.CANCELLED).count()
    else:
        attendee_count = EventRSVP.objects.filter(event=event, status=EventRSVP.RsvpStatus.YES).count()
    pending = WaitlistOffer.objects.filter(
        event=event,
        status=WaitlistOffer.WaitlistOfferStatus.PENDING,
        expires_at__gt=now,
        is_cutoff_batch=False,
    ).count()
    return attendee_count, pending


def event_remaining_capacity(event: Event) -> int | None:
    """Spots left under the event-wide cap, or ``None`` when the event is uncapped.

    Counts non-cancelled tickets plus capacity-reserving pending waitlist offers,
    matching ``BatchTicketService.assert_event_capacity``, which counts tickets
    even on events with ``requires_ticket=False``. Skips all queries for uncapped
    events.
    """
    if event.effective_capacity == 0:
        return None
    attendee_count, pending = _count_attendees_and_pending(event, count_tickets=True)
    return max(0, event.effective_capacity - attendee_count - pending)


@transaction.atomic
def create_admin_offer(
    event_id: uuid.UUID,
    user_id: uuid.UUID,
    expires_at: datetime.datetime,
) -> WaitlistOffer:
    """Create a manual admin offer with capacity + uniqueness enforcement.

    Locks the Event row, recomputes available capacity (excluding cutoff
    offers), and rejects if no room. Raises ``ValueError("capacity")`` if
    the event is already at capacity, or ``IntegrityError`` (propagated from
    the unique constraint) if the user already has a PENDING offer. Raises
    ``HttpError`` 400 if the user cannot attend (``able_to_attend``).
    """
    event = get_object_or_404(Event.objects.select_for_update(), pk=event_id)
    _refuse_unable_to_attend(event, user_id)

    if event.effective_capacity > 0:
        attendee_count, pending = _count_attendees_and_pending(event)
        if attendee_count + pending >= event.effective_capacity:
            raise ValueError("capacity")

    return WaitlistOffer.objects.create(
        event_id=event_id,
        user_id=user_id,
        expires_at=expires_at,
        batch_id=uuid.uuid4(),
        is_cutoff_batch=False,
    )


@transaction.atomic
def reactivate_admin_offer(
    event_id: uuid.UUID,
    offer_id: uuid.UUID,
    expires_at: datetime.datetime,
) -> WaitlistOffer:
    """Reactivate an EXPIRED/REVOKED offer back to PENDING.

    Locks the Event row, then the offer row (lock-order matches every other
    writer in this module — process_waitlist_for_event, _assert_capacity,
    create_admin_offer — to avoid deadlock against concurrent claims).
    Enforces capacity, then flips the offer back to PENDING with a fresh
    ``expires_at``. The caller is expected to validate that the offer's
    current status is EXPIRED or REVOKED before invoking this function.
    Raises ``ValueError("capacity")`` when the event has no room, or
    ``IntegrityError`` if another PENDING offer for the same (event, user)
    lands between the check and save. Raises ``HttpError`` 400 if the user
    cannot attend (``able_to_attend``).
    """
    event = get_object_or_404(Event.objects.select_for_update(), pk=event_id)
    offer = get_object_or_404(WaitlistOffer.objects.select_for_update(), pk=offer_id, event_id=event_id)
    _refuse_unable_to_attend(event, offer.user_id)

    if event.effective_capacity > 0:
        attendee_count, pending = _count_attendees_and_pending(event)
        if attendee_count + pending >= event.effective_capacity:
            raise ValueError("capacity")

    offer.status = WaitlistOffer.WaitlistOfferStatus.PENDING
    offer.expires_at = expires_at
    offer.claimed_at = None
    offer.notified_at = None
    offer.save(update_fields=["status", "expires_at", "claimed_at", "notified_at"])
    # A ban that commits after the check above does not see this offer yet.
    clear_shut_out_from_waitlists_on_commit(event.organization)
    return offer


@transaction.atomic
def revoke_all_pending_offers(event_id: uuid.UUID) -> int:
    """Mark every PENDING WaitlistOffer for an event as REVOKED.

    Used when the event is cancelled or its waitlist is closed. Any PENDING
    offer — including those past their ``expires_at`` that the hourly sweeper
    hasn't transitioned yet — is flipped to REVOKED, making the lifecycle
    explicit at the moment the admin took action.

    Args:
        event_id: UUID of the event whose pending offers should be revoked.

    Returns:
        The number of WaitlistOffer rows transitioned to REVOKED.
    """
    return (
        WaitlistOffer.objects.select_for_update()
        .filter(event_id=event_id, status=WaitlistOffer.WaitlistOfferStatus.PENDING)
        .update(status=WaitlistOffer.WaitlistOfferStatus.REVOKED)
    )


def enqueue_waitlist_processing(event_id: uuid.UUID) -> None:
    """Schedule waitlist processing after the current transaction commits.

    Safe to call multiple times in a single transaction; the underlying task
    is idempotent via the Event row lock.

    The dispatch is independent of the other commit callbacks: a dispatch that fails is
    logged as ``waitlist_dispatch_failed`` with the event id, and the callbacks after it
    still run (``common.utils.on_commit_independent``).

    Args:
        event_id: UUID of the event to process.
    """
    from events.tasks import process_waitlist_for_event_task

    event_id_str = str(event_id)
    on_commit_independent(
        functools.partial(process_waitlist_for_event_task.delay, event_id_str),
        "waitlist_dispatch_failed",
        event_id=event_id_str,
    )


def _dispatch_offer_notifications(offer_ids: list[uuid.UUID]) -> None:
    """Dispatch WAITLIST_SPOT_AVAILABLE notifications for fresh offers at commit.

    Each offer has its own commit callback: a failed dispatch is logged with the offer id,
    and the other offers in the batch still get their notification (#1488).

    Args:
        offer_ids: UUIDs of the WaitlistOffer rows to notify about.
    """
    from events.tasks import send_waitlist_offer_notification_task

    for offer_id in map(str, offer_ids):
        on_commit_independent(
            functools.partial(send_waitlist_offer_notification_task.delay, offer_id),
            "waitlist_offer_notification_dispatch_failed",
            offer_id=offer_id,
        )
