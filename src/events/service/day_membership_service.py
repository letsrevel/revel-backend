"""Day memberships: TEMPORARY register records granted by tickets (#1320).

A ticket whose tier has ``grants_membership_tier`` set grants a TEMPORARY ``MembershipRecord`` covering the
event window. Records never touch ``OrganizationMember`` (no platform privileges); they exist for the
organization's legal register and for the door-scan ``membership`` block.

All writes live here. Hook sites: the Ticket ``post_save`` receiver (``on_ticket_status_change``) and the
bulk writers that skip signals (``on_tickets_issued``).

A ticket for another person (#2072, a ``TicketDayMember`` row) never gives a membership to the buyer. The
hooks queue the person's emails and delete their data; the check-in writes the record (``grant_for_person``).
"""

import typing as t
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Case, DateTimeField, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Value, When
from django.utils import timezone

from common.utils import get_or_create_with_race_protection
from events.models import (
    CheckboxAcceptance,
    Event,
    EventQuestionnaireSubmission,
    MembershipRecord,
    MembershipRecordAcceptanceMethod,
    MembershipRecordKind,
    MembershipTier,
    OrganizationQuestionnaire,
    Ticket,
    TicketDayMember,
    TicketTier,
)
from events.service import checkbox_service, day_member_email, day_member_service, day_member_texts, day_member_view
from events.service.holder_visibility import STAFF_SALE_SOURCES
from events.service.member_register_service import _FULL_NAME_MAX, _snapshot_full_name
from events.utils import membership_access
from events.utils.blacklist import get_hard_blacklisted_user_ids
from events.utils.erased_holder import holder_email
from questionnaires.models import Questionnaire, QuestionnaireEvaluation, QuestionnaireSubmission

_ATTENDING = tuple(Ticket.ATTENDING_STATUSES)


@dataclass(frozen=True)
class MembershipSummary:
    """What door staff see about a scanned person's membership."""

    kind: MembershipRecordKind
    tier_name: str
    valid_until: datetime | None


def _event_window(event: Event) -> tuple[datetime, datetime]:
    return event.start, max(event.end, event.start)


def _admission_evidence(user_id: UUID, event: Event, *, via_pass: bool = False) -> QuestionnaireSubmission | None:
    """Newest READY admission submission the admission gate would accept for this event (or its series).

    Mirrors ``event_manager``: PUBLISHED questionnaire, a ``per_event`` one needs a submission made for THIS
    event, a rejected evaluation never counts, and when the org questionnaire requires evaluation a
    pending-review one does not count either, nor does an approval older than
    ``max_submission_age``. For a ticket issued by a series pass (``via_pass``) a
    series-linked ``per_event`` questionnaire is also satisfied by a submission for ANY event of the series,
    which is what the pass purchase gate accepted.
    """
    scope = Q(questionnaire__org_questionnaires__events=event)
    if event.event_series_id:
        scope |= Q(questionnaire__org_questionnaires__event_series=event.event_series_id)
    for_this_event = Exists(EventQuestionnaireSubmission.objects.filter(event=event, submission=OuterRef("pk")))
    evaluation_status = QuestionnaireEvaluation.QuestionnaireEvaluationStatus
    per_event_ok = Q(questionnaire__org_questionnaires__per_event=False) | Q(for_this_event)
    if via_pass and event.event_series_id:
        for_series = Exists(
            EventQuestionnaireSubmission.objects.filter(
                event__event_series_id=event.event_series_id, submission=OuterRef("pk")
            )
        )
        per_event_ok |= Q(questionnaire__org_questionnaires__event_series=event.event_series_id) & Q(for_series)
    return (
        QuestionnaireSubmission.objects.ready()
        .filter(
            scope,
            per_event_ok,
            user_id=user_id,
            questionnaire__status=Questionnaire.QuestionnaireStatus.PUBLISHED,
            questionnaire__org_questionnaires__questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
        )
        .exclude(evaluation__status=evaluation_status.REJECTED)
        .exclude(
            Q(questionnaire__org_questionnaires__requires_evaluation=True),
            evaluation__status=evaluation_status.PENDING_REVIEW,
        )
        .exclude(
            Q(questionnaire__org_questionnaires__requires_evaluation=True),
            Q(questionnaire__org_questionnaires__max_submission_age__gt=timedelta(0)),
            evaluation__status=evaluation_status.APPROVED,
            evaluation__updated_at__lt=ExpressionWrapper(
                Value(timezone.now(), output_field=DateTimeField())
                - F("questionnaire__org_questionnaires__max_submission_age"),
                output_field=DateTimeField(),
            ),
        )
        .select_related("questionnaire")
        .order_by(F("submitted_at").desc(nulls_last=True), "-created_at")
        .first()
    )


def _is_banned(organization_id: UUID, user_id: UUID) -> bool:
    """BANNED member or hard-blacklisted (a blacklist entry bans without creating a membership row)."""
    return (
        membership_access.banned_memberships().filter(organization_id=organization_id, user_id=user_id).exists()
        or get_hard_blacklisted_user_ids(organization_id).filter(pk=user_id).exists()
    )


def _revoke_if_banned(organization_id: UUID, user_id: UUID) -> None:
    """Revoke the user's upcoming records if a ban has committed (idempotent)."""
    if _is_banned(organization_id, user_id):
        revoke_upcoming_for_ban(organization_id, user_id)


def _recheck_ban_after_commit(organization_id: UUID, user_id: UUID) -> None:
    """After the surrounding transaction commits, revoke what a concurrently committed ban could not see.

    A ban and a grant that overlap each miss the other: the grant checked before the ban committed, the ban's
    revoke ran before the record committed. Each side re-reads after its own commit, so one of them sees both.
    """
    transaction.on_commit(lambda: _revoke_if_banned(organization_id, user_id))


def _checkbox_copy(ticket: Ticket, acceptance: CheckboxAcceptance | None) -> list[dict[str, t.Any]]:
    """The register's own copy of the answers that concern the ticket (#2071), each with its time."""
    if acceptance is None:
        return []
    answered_at = acceptance.answered_at.isoformat()
    entries = checkbox_service.answers_for_ticket(acceptance.answers, ticket.event_id, ticket.tier_id)
    return [{**entry, "answered_at": answered_at} for entry in entries]


def _record_kwargs(
    ticket: Ticket,
    granted_tier: MembershipTier,
    event: Event,
    submission: QuestionnaireSubmission | None,
    acceptance: CheckboxAcceptance | None = None,
) -> dict[str, t.Any]:
    valid_from, valid_until = _event_window(event)
    user = ticket.user
    if user.erased_at:
        # An erased account has no name or real email: record the holder snapshot that the ticket keeps.
        full_name = (ticket.guest_name or holder_email(ticket))[:_FULL_NAME_MAX]
    elif ticket.sale_source in STAFF_SALE_SOURCES or ticket.unconfirmed_guest:
        # Staff-issued, or a guest checkout that never proved its email (#1430): record only what the
        # ticket carries, never the account's own names.
        full_name = (ticket.guest_name or user.email)[:_FULL_NAME_MAX]
    else:
        full_name = _snapshot_full_name(user)
    return {
        "organization_id": event.organization_id,
        "user": user,
        "full_name": full_name,
        "email": holder_email(ticket),
        "kind": MembershipRecord.Kind.TEMPORARY,
        "tier": granted_tier,
        "tier_name": granted_tier.name,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "source": MembershipRecord.Source.TICKET,
        "ticket": ticket,
        "event": event,
        "questionnaire_submission": submission,
        "accepted_at": (submission.submitted_at or submission.created_at) if submission else None,
        "questionnaire_name": submission.questionnaire.name if submission else "",
        "accepted_checkboxes": _checkbox_copy(ticket, acceptance),
    }


def _sync_locked_windows(events: Iterable[Event]) -> None:
    """Re-read each event's dates under a row lock, so a concurrent date edit can't be missed.

    A grant that read the event before the edit committed would otherwise write a record with the old window
    after ``resync_event_window`` already ran. Locking the event row first matches the edit path's lock order.

    ``NO KEY``: a transaction that numbered a ticket takes ``KEY SHARE`` on the event at its commit, while it holds
    the number sequence that this caller locks next. ``FOR UPDATE`` would deadlock with it.
    """
    by_id = {event.pk: event for event in events}
    rows = (
        Event.objects.select_for_update(no_key=True)
        .filter(pk__in=by_id)
        .order_by("pk")
        .values_list("pk", "start", "end")
    )
    for pk, start, end in rows:
        by_id[pk].start, by_id[pk].end = start, end


def _grant(ticket: Ticket, granted_tier: MembershipTier, event: Event) -> None:
    """Create (or reopen) the ticket's day-membership record. Idempotent: one row per ticket.

    A banned person is granted nothing and a ban-revoked record is not reopened. The ban is checked inside
    the transaction, right before the write; a ban that commits concurrently is caught by the post-commit
    recheck (see ``_recheck_ban_after_commit``).
    """
    with transaction.atomic():
        _sync_locked_windows([event])
        valid_from, valid_until = _event_window(event)
        if _is_banned(event.organization_id, ticket.user_id):
            return
        existing = MembershipRecord.objects.select_for_update().filter(ticket=ticket).first()
        if existing is not None:
            if existing.ended_reason == MembershipRecord.EndedReason.REVOKED:
                existing.ended_reason = None
                existing.valid_from = valid_from
                existing.valid_until = valid_until
                existing.save(update_fields=["ended_reason", "valid_from", "valid_until", "updated_at"])
            _recheck_ban_after_commit(event.organization_id, ticket.user_id)
            return
        kwargs = _record_kwargs(
            ticket,
            granted_tier,
            event,
            _admission_evidence(ticket.user_id, event, via_pass=ticket.held_pass_id is not None),
            ticket.checkbox_acceptance,
        )
        get_or_create_with_race_protection(MembershipRecord, Q(ticket=ticket), kwargs)
        _recheck_ban_after_commit(event.organization_id, ticket.user_id)


def grant_for_person(
    ticket: Ticket,
    row: TicketDayMember,
    event: Event,
    accepted_at: datetime,
    method: MembershipRecordAcceptanceMethod,
) -> MembershipRecord | None:
    """The register entry of the other person of a ticket, written at their check-in (#2072).

    The entry has no account and nothing of the buyer. The caller holds the locks of the ticket and of the
    row, checked the bans, and blanks the row in the same transaction.

    Args:
        ticket: The locked ticket, with ``tier.grants_membership_tier``.
        row: The locked row, still with the person's data.
        event: The event of the ticket.
        accepted_at: The check-in time.
        method: Whether the person showed their own code, or staff confirmed them.

    Returns:
        The new entry, or the one that this person already has for the event and tier. None when the tier
        grants nothing.
    """
    granted = ticket.tier.grants_membership_tier
    if granted is None:
        return None
    _sync_locked_windows([event])  # this lock also serialises two tickets of one person
    # Only an entry that a check-in wrote: the entry of the person's own unused ticket can still be revoked.
    existing = (
        MembershipRecord.objects.filter(
            event=event,
            kind=MembershipRecord.Kind.TEMPORARY,
            tier=granted,
            email__iexact=row.email,
            acceptance_method__isnull=False,
        )
        .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
        .first()
    )
    if existing is not None:
        return existing
    valid_from, valid_until = _event_window(event)
    record, _created = get_or_create_with_race_protection(
        MembershipRecord,
        Q(ticket=ticket),
        {
            "organization_id": event.organization_id,
            "user": None,
            "full_name": row.full_name,
            "email": row.email,
            "kind": MembershipRecord.Kind.TEMPORARY,
            "tier": granted,
            "tier_name": granted.name,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "source": MembershipRecord.Source.TICKET,
            "ticket": ticket,
            "event": event,
            "accepted_at": accepted_at,
            "acceptance_method": method,
            "accepted_checkboxes": day_member_texts.register_entries(row, accepted_at, method),
        },
    )
    return record


def summary_of_day_record(record: MembershipRecord) -> MembershipSummary:
    """The door's view of one TEMPORARY record."""
    return MembershipSummary(MembershipRecord.Kind.TEMPORARY, record.tier_name, record.valid_until)


def _revoke(ticket: Ticket, *, ignore_start: bool = False) -> None:
    """Revoke the ticket's record if the event has not started (unless ``ignore_start``) and never checked in."""
    if ticket.checked_in_at is not None:
        return
    with transaction.atomic():
        record = (
            MembershipRecord.objects.select_for_update()
            .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
            .filter(ticket=ticket)
            .first()
        )
        if record is None or (not ignore_start and ticket.event.start <= timezone.now()):
            return
        record.ended_reason = MembershipRecord.EndedReason.REVOKED
        record.save(update_fields=["ended_reason", "updated_at"])


def _has_person(ticket: Ticket) -> bool:
    """Whether another person uses the ticket. No query for a ticket whose tier grants nothing."""
    if ticket.group_id is not None or ticket.held_pass_id is not None:
        return False  # group tickets and series passes take no other people
    if Ticket.day_member.is_cached(ticket):
        return day_member_view.person_of(ticket) is not None
    # ponytail: a tier that stopped granting after the sale is not looked at here, so the ticket email waits
    # for the hourly ``requeue_lost``. A cancellation always looks for the row (``_cancel_person``).
    if ticket.tier.grants_membership_tier_id is None:
        return False
    return TicketDayMember.objects.filter(ticket_id=ticket.pk).exists()


def _cancel_person(ticket: Ticket) -> None:
    """Settle the person's data in the transaction that cancels the ticket. The caller holds the ticket lock.

    The tier's grant is not looked at: it can be gone since the sale. One query for a ticket without a person.
    """
    if ticket.group_id is not None or ticket.held_pass_id is not None:
        return  # group tickets and series passes take no other people
    if Ticket.day_member.is_cached(ticket):
        if day_member_view.person_of(ticket) is None:
            return
    elif not TicketDayMember.objects.filter(ticket_id=ticket.pk).exists():
        return
    with transaction.atomic():
        row = TicketDayMember.objects.select_for_update().filter(ticket_id=ticket.pk).first()
        if row is not None:
            day_member_service.cancel(row)


def on_ticket_status_change(ticket: Ticket, old_status: str | None, *, revoke_ignoring_start: bool = False) -> None:
    """Grant or revoke the day membership for a ticket whose committed status moved from ``old_status``.

    ``revoke_ignoring_start`` skips the "event has not started" check on revoke, for callers that decided it
    earlier (bulk event cancellation decides at fan-out time). Never revokes after a check-in.

    A ticket for another person gets no record here: ACTIVE queues their email, CANCELLED tells them and
    deletes their data (``day_member_service.cancel``).
    """
    if old_status == ticket.status:
        return
    was_attending = old_status in _ATTENDING
    if ticket.status == Ticket.TicketStatus.CANCELLED:
        _cancel_person(ticket)
    if ticket.status in _ATTENDING and not was_attending:
        # ponytail: enabling ``grants_membership_tier`` on a tier with tickets already sold grants nothing
        # retroactively (no status transition happens). Upgrade path: an explicit backfill action.
        granted = ticket.tier.grants_membership_tier
        if _has_person(ticket):
            if ticket.status == Ticket.TicketStatus.ACTIVE:
                day_member_email.queue_for_tickets([ticket])
        elif granted is not None:
            _grant(ticket, granted, ticket.event)
    elif was_attending and ticket.status not in _ATTENDING and old_status != Ticket.TicketStatus.CHECKED_IN:
        _revoke(ticket, ignore_start=revoke_ignoring_start)


def _without_persons(tickets: list[Ticket]) -> list[Ticket]:
    """The tickets that the holder uses. One query at most.

    For the others that are ACTIVE it queues the email to the person.
    """
    ids = [ticket.pk for ticket in tickets if ticket.held_pass_id is None]
    if not ids:
        return tickets
    persons = set(TicketDayMember.objects.filter(ticket_id__in=ids).values_list("ticket_id", flat=True))
    if not persons:
        return tickets
    active = [x for x in tickets if x.pk in persons and x.status == Ticket.TicketStatus.ACTIVE]
    day_member_email.queue_for_tickets(active)
    return [ticket for ticket in tickets if ticket.pk not in persons]


def on_tickets_issued(tickets: Sequence[Ticket], old_status: str | None = None) -> None:
    """Grant day memberships for bulk-written tickets that are now attending (bulk writers skip signals).

    Call BEFORE ``assign_ticket_numbers`` (lock order: ... Ticket -> MembershipRecord -> TicketNumberSequence).
    The cost is constant in the number of tickets (per buyer for the evidence lookup): one lock over the
    tickets' existing records (only when ``old_status`` is set, i.e. a PENDING -> ACTIVE confirm, since freshly
    created tickets have none), reopening revoked ones in bulk, and one ``bulk_create`` for the rest. Bans are
    re-checked inside the transaction, right before the writes. Tickets for other people get no record: one
    query finds them, and their email is queued. Their rows must exist before this call.
    """
    if old_status in _ATTENDING:
        return
    attending = [ticket for ticket in tickets if ticket.status in _ATTENDING]
    if not attending:
        return
    tiers = {
        tier.pk: tier
        for tier in TicketTier.objects.filter(
            pk__in={ticket.tier_id for ticket in attending}, grants_membership_tier__isnull=False
        )
        .select_related("grants_membership_tier")
        .defer("checkboxes")
    }
    granting = _without_persons([ticket for ticket in attending if ticket.tier_id in tiers])
    if not granting:
        return
    events = Event.objects.defer("checkboxes").in_bulk({ticket.event_id for ticket in granting})
    evidence: dict[tuple[UUID, UUID, bool], QuestionnaireSubmission | None] = {}
    for ticket in granting:
        key = (ticket.user_id, ticket.event_id, ticket.held_pass_id is not None)
        if key not in evidence:
            evidence[key] = _admission_evidence(ticket.user_id, events[ticket.event_id], via_pass=key[2])
    _write_records(granting, tiers, events, evidence, lock_existing=old_status is not None)


def _write_records(
    granting: list[Ticket],
    tiers: dict[UUID, TicketTier],
    events: dict[UUID, Event],
    evidence: dict[tuple[UUID, UUID, bool], QuestionnaireSubmission | None],
    *,
    lock_existing: bool,
) -> None:
    """Create / reopen the records for ``granting`` in one transaction, re-checking bans right before the writes."""
    with transaction.atomic():
        _sync_locked_windows(events.values())
        existing: dict[UUID, MembershipRecord] = {}
        if lock_existing:
            existing = {
                record.ticket_id: record  # type: ignore[misc]
                for record in MembershipRecord.objects.select_for_update().filter(
                    ticket_id__in=[ticket.pk for ticket in granting]
                )
            }
        org_ids = {e.organization_id for e in events.values()}
        user_ids = {ticket.user_id for ticket in granting}
        banned = set(
            membership_access.banned_memberships()
            .filter(organization_id__in=org_ids, user_id__in=user_ids)
            .values_list("organization_id", "user_id")
        )
        for org_id in org_ids:
            banned.update((org_id, uid) for uid in get_hard_blacklisted_user_ids(org_id).filter(pk__in=user_ids))
        reopened: list[MembershipRecord] = []
        created: list[MembershipRecord] = []
        written: set[tuple[UUID, UUID]] = set()
        # One query for all the answers, none when no ticket has any.
        acceptances = CheckboxAcceptance.objects.in_bulk(
            {x.checkbox_acceptance_id for x in granting if x.checkbox_acceptance_id and x.pk not in existing}
        )
        for ticket in granting:
            event = events[ticket.event_id]
            if (event.organization_id, ticket.user_id) in banned:
                continue
            record = existing.get(ticket.pk)
            if record is None:
                granted = t.cast(MembershipTier, tiers[ticket.tier_id].grants_membership_tier)
                key = (ticket.user_id, ticket.event_id, ticket.held_pass_id is not None)
                acceptance = acceptances.get(t.cast(UUID, ticket.checkbox_acceptance_id))
                created.append(MembershipRecord(**_record_kwargs(ticket, granted, event, evidence[key], acceptance)))
                written.add((event.organization_id, ticket.user_id))
            elif _reopen(record, event):
                reopened.append(record)
                written.add((event.organization_id, ticket.user_id))
        if reopened:
            MembershipRecord.objects.bulk_update(reopened, ["ended_reason", "valid_from", "valid_until", "updated_at"])
        MembershipRecord.objects.bulk_create(created)
        for org_id, user_id in written:
            _recheck_ban_after_commit(org_id, user_id)


def _reopen(record: MembershipRecord, event: Event) -> bool:
    """Reset a ban/cancel-revoked record to the event's window in memory; False if it was not revoked."""
    if record.ended_reason != MembershipRecord.EndedReason.REVOKED:
        return False
    record.ended_reason = None
    record.valid_from, record.valid_until = _event_window(event)
    record.updated_at = timezone.now()
    return True


def revoke_for_deleted_event(event: Event) -> int:
    """Revoke the ticket-granted day records (not checked-in ones) of an event deleted before it starts."""
    return (
        MembershipRecord.objects.filter(
            event=event,
            kind=MembershipRecord.Kind.TEMPORARY,
            source=MembershipRecord.Source.TICKET,
            valid_from__gt=timezone.now(),
        )
        .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
        .exclude(ticket__checked_in_at__isnull=False)
        .update(ended_reason=MembershipRecord.EndedReason.REVOKED, updated_at=timezone.now())
    )


def revoke_upcoming_for_ban(organization_id: UUID, user_id: UUID) -> int:
    """Revoke the user's TEMPORARY records in the org that have not started yet. Ongoing/past/checked-in ones stay."""
    return (
        MembershipRecord.objects.filter(
            organization_id=organization_id,
            user_id=user_id,
            kind=MembershipRecord.Kind.TEMPORARY,
            valid_from__gt=timezone.now(),
        )
        .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
        .exclude(ticket__checked_in_at__isnull=False)
        .update(ended_reason=MembershipRecord.EndedReason.REVOKED, updated_at=timezone.now())
    )


def resync_event_window(event: Event) -> int:
    """Move the event's non-revoked day-membership records to the event's current dates."""
    valid_from, valid_until = _event_window(event)
    return (
        MembershipRecord.objects.filter(
            event=event, kind=MembershipRecord.Kind.TEMPORARY, source=MembershipRecord.Source.TICKET
        )
        .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
        .update(valid_from=valid_from, valid_until=valid_until, updated_at=timezone.now())
    )


def membership_summary(organization_id: UUID, user_id: UUID, *, ticket: Ticket | None) -> MembershipSummary | None:
    """The person's membership for the door: an open STANDARD record wins, else the ticket's day record.

    One query: both candidates are fetched together, ordered standard first.
    """
    standard = Q(kind=MembershipRecord.Kind.STANDARD, valid_until__isnull=True)
    candidates = standard if ticket is None else standard | Q(kind=MembershipRecord.Kind.TEMPORARY, ticket=ticket)
    record = (
        MembershipRecord.objects.filter(candidates, organization_id=organization_id, user_id=user_id)
        .exclude(ended_reason=MembershipRecord.EndedReason.REVOKED)
        .order_by(Case(When(kind=MembershipRecord.Kind.STANDARD, then=0), default=1, output_field=IntegerField()))
        .first()
    )
    if record is None:
        return None
    if record.kind == MembershipRecord.Kind.STANDARD:
        return MembershipSummary(MembershipRecord.Kind.STANDARD, record.tier_name, None)
    return MembershipSummary(MembershipRecord.Kind.TEMPORARY, record.tier_name, record.valid_until)
