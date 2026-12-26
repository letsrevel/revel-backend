"""Staff writes to an event RSVP: create or update on behalf of a user, update, and delete."""

import typing as t

from django.db import transaction
from django.shortcuts import get_object_or_404

from events import models
from events.service import update_db_instance
from events.service.waitlist_service import enqueue_waitlist_processing
from events.service.ways_in import assert_staff_can_issue
from webhooks.service import org_events

if t.TYPE_CHECKING:
    from accounts.models import RevelUser
    from events import schema

_YES = models.EventRSVP.RsvpStatus.YES


@transaction.atomic
def upsert_rsvp(event: models.Event, user: "RevelUser", status: str, note: str) -> models.EventRSVP:
    """Create or update the RSVP of ``user`` on behalf of staff, and wake the waitlist when a YES goes away.

    A new row is staff-made. An existing row keeps its origin. A cancelled or finished event refuses every answer.

    Raises:
        HttpError: 400 when the event is cancelled or finished.
    """
    # First lock, as in EventManager.rsvp: an event deleted meanwhile answers 404, not a foreign-key error (#1824).
    locked_event = get_object_or_404(models.Event.objects.select_for_update(no_key=True), pk=event.pk)
    assert_staff_can_issue(locked_event)
    # Capture the prior status (if any) before the upsert: a YES -> non-YES change frees a seat.
    prior_status = models.EventRSVP.objects.filter(event=event, user=user).values_list("status", flat=True).first()
    rsvp, _created = models.EventRSVP.objects.update_or_create(
        event=event,
        user=user,
        defaults={"status": status, "note": note},
        create_defaults={"status": status, "note": note, "source": models.EventRSVP.Source.STAFF},
    )
    if prior_status == _YES and status != _YES:
        enqueue_waitlist_processing(event.id)
    org_events.emit_rsvp_updated(rsvp, prior_status)
    return rsvp


@transaction.atomic
def update_rsvp(rsvp: models.EventRSVP, payload: "schema.RSVPUpdateSchema") -> models.EventRSVP:
    """Apply a staff update to ``rsvp`` and wake the waitlist when a YES goes away.

    On a cancelled or finished event only a change to YES is refused: staff can still correct the record.

    Raises:
        HttpError: 400 when the answer changes to YES and the event is cancelled or finished.
    """
    locked_event = get_object_or_404(models.Event.objects.select_for_update(no_key=True), pk=rsvp.event_id)
    # Read again under the event lock, which upsert_rsvp and EventManager.rsvp take: the caller's row can be stale.
    rsvp = get_object_or_404(models.EventRSVP, pk=rsvp.pk)
    if payload.status == _YES and rsvp.status != _YES:
        assert_staff_can_issue(locked_event)
    prior_status = rsvp.status
    updated = update_db_instance(rsvp, payload)
    if prior_status == _YES and updated.status != _YES:
        enqueue_waitlist_processing(rsvp.event_id)
    org_events.emit_rsvp_updated(updated, prior_status)
    return updated


def delete_rsvp(rsvp: models.EventRSVP) -> None:
    """Delete ``rsvp``. Deleting a YES frees a seat, so the waitlist wakes."""
    org_events.emit_rsvp_deleted(rsvp)
    was_yes = rsvp.status == _YES
    event_id = rsvp.event_id
    rsvp.delete()
    if was_yes:
        enqueue_waitlist_processing(event_id)
