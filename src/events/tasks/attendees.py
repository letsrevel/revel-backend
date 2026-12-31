"""Celery tasks for attendee visibility flags and guest confirmation emails."""

import functools
import hashlib
import typing as t
from datetime import timedelta
from uuid import UUID

import jwt
import structlog
from celery import shared_task
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from accounts.models import RevelUser
from accounts.utils.language import recipient_language
from common.keys import decode_jwt, verification_keys
from common.models import SiteSettings
from common.tasks import send_email
from common.utils import on_commit_independent, render_plain_text
from events.models import AttendeeVisibilityFlag, Event, EventInvitation, EventRSVP, Organization, Ticket
from events.service.day_member_guest_store import GUEST_TOKEN_LIFETIME
from events.utils.attendance import attending_user_ids
from events.utils.frontend_urls import frontend_base_url_for
from notifications.service.org_sender import SENDER_ORG_FIELDS, is_white_label_tenant, org_from_address, org_reply_to

logger = structlog.get_logger(__name__)


def visibility_rebuild_lock_key(event_id: str) -> int:
    """Derive a stable signed 64-bit Postgres advisory-lock key for a per-event visibility rebuild.

    The key is namespaced so it can't collide with other advisory-lock users, and is
    derived deterministically from the event UUID so every worker rebuilding the same
    event's matrix contends on the same lock.
    """
    digest = hashlib.sha256(f"events.attendee_visibility:{event_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


# 24 hours covers a long broker outage (the sweep itself cannot run during one); updated_at is indexed.
RECONCILE_WINDOW = timedelta(hours=24)
# A rebuild that is only queued is not lost: activity of the last minutes is left for the next run.
# ponytail: a worker backlog longer than the grace makes the sweep queue a duplicate rebuild for each event that
# waits; a rebuild sets the count to the live value, so it stops after one run. A per-event "dispatched" mark
# would avoid the duplicate. A rebuild that fails every time (for one event) is queued again on every run for
# the whole window; its own failure log is the signal for that. Lost rebuilds whose changes cancel out in the
# count (a lost cancel and a lost bulk issue on one event) are not found: the counts match. Nor is a rebuild that
# wrote the count and then failed in its flag phase (the count is written first on purpose, so capacity reads stay
# current; the failure is a task error). A stored "rebuild needed" mark that the rebuild clears would find both
# (#1568, option A).
RECONCILE_GRACE = timedelta(minutes=5)


@shared_task(name="events.reconcile_attendee_counts")
def reconcile_attendee_counts() -> int:
    """Dispatch the attendee rebuild again for an event whose stored count no longer matches (#1568).

    A ``bulk_create`` or ``bulk_update`` of tickets (the series pass paths) skips ``post_save``, so its
    after-commit dispatch is the only rebuild, and a broker failure loses it. A lost rebuild leaves
    ``attendee_count`` stale, because the new tickets are not counted. So the sweep takes the events with a
    ticket or an RSVP whose ``updated_at`` is between ``RECONCILE_WINDOW`` and ``RECONCILE_GRACE`` ago, and
    compares the stored count with the live one (attending tickets plus YES RSVPs, as
    ``build_attendee_visibility_flags`` counts). It runs every 15 minutes.

    It finds only a write that stamps ``updated_at``: a ``bulk_create``, a full save of a fully loaded instance,
    a ``bulk_update`` that lists ``updated_at``, or a ``save(update_fields=...)`` that lists it. A
    ``save(update_fields=["status"])`` or a delete leaves no trace in the window.

    Returns:
        The number of events dispatched.
    """
    now = timezone.now()
    window = {"updated_at__gte": now - RECONCILE_WINDOW, "updated_at__lt": now - RECONCILE_GRACE}
    tickets = (
        Ticket.objects.attending()
        .filter(event=OuterRef("pk"))
        .order_by()
        .values("event")
        .annotate(n=Count("pk"))
        .values("n")
    )
    rsvps = (
        EventRSVP.objects.filter(event=OuterRef("pk"), status=EventRSVP.RsvpStatus.YES)
        .order_by()
        .values("event")
        .annotate(n=Count("pk"))
        .values("n")
    )
    # The candidates come from the indexed updated_at range as subqueries (order_by() drops Ticket's default
    # ordering), so the database builds the set and no id list goes through Python.
    recent = Q(pk__in=Ticket.objects.filter(**window).order_by().values("event_id")) | Q(
        pk__in=EventRSVP.objects.filter(**window).order_by().values("event_id")
    )
    stale = list(
        Event.objects.filter(recent)
        .annotate(live=Coalesce(Subquery(tickets), 0) + Coalesce(Subquery(rsvps), 0))
        .exclude(attendee_count=F("live"))
        .values_list("pk", flat=True)
    )
    for event_id in stale:
        build_attendee_visibility_flags.delay(str(event_id))
    if stale:
        logger.warning("attendee_count_drift_rebuilt", events=len(stale), event_ids=[str(e) for e in stale[:50]])
    return len(stale)


@shared_task(name="events.tasks.build_attendee_visibility_flags")
def build_attendee_visibility_flags(event_id: str) -> None:
    """A task that builds flags for attendee visibility events.

    Optimized to use batch visibility resolution with prefetched data
    to avoid N+1 queries. Uses VisibilityContext for O(1) lookups.
    """
    from events.service.user_preferences_service import VisibilityContext, resolve_visibility_fast

    # Update attendee count atomically with a lock to prevent race conditions.
    # Multiple tasks may run concurrently when tickets are confirmed rapidly;
    # this ensures the count is read and written while holding the lock.
    with transaction.atomic():
        # The event row only: Organization comes before Event in the lock order, and a publish holds the org (#1882).
        event = Event.objects.with_organization().select_for_update(of=("self",)).filter(pk=event_id).first()
        if event is None:
            # Dispatched by a Ticket/RSVP post_delete cascaded from event.delete() (#937)
            return
        ticket_count = Ticket.objects.attending().filter(event=event).count()
        rsvp_count = EventRSVP.objects.filter(event=event, status=EventRSVP.RsvpStatus.YES).count()
        event.attendee_count = ticket_count + rsvp_count
        event.save(update_fields=["attendee_count"])

    with transaction.atomic():
        # Serialize concurrent rebuilds of the same event's matrix. Every confirmed
        # ticket/RSVP dispatches this task, so a checkout rush runs several rebuilds
        # at once and the delete + bulk_create below interleave row locks across
        # workers and deadlock. A transaction-scoped advisory lock keyed on the event
        # serializes the rebuild without touching the Event row that checkout paths
        # select_for_update (so it adds no checkout latency). Released automatically
        # at commit/rollback.
        #
        # The lock is taken FIRST, before the visibility snapshot below: a task that
        # waits here must read the state left by the rebuild it waited on, otherwise
        # it would overwrite a newer matrix with stale flags.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [visibility_rebuild_lock_key(event_id)])

        # Re-fetch event without a row lock for visibility flag building (read-only).
        # The first block's row lock is released at its commit, so the event can have
        # been deleted in between (#937).
        event = Event.objects.with_organization().filter(pk=event_id).first()
        if event is None:
            return

        organization = event.organization
        owner_id = organization.owner_id
        staff_ids = {sm.id for sm in organization.staff_members.all()}

        # Pre-load all relationship data in 4 queries (instead of N queries per pair)
        context = VisibilityContext.for_event(event, owner_id, staff_ids)

        # Users attending the event (for visibility purposes)
        attendee_ids = attending_user_ids(event.pk)
        # Prefetch general_preferences to avoid N+1 when accessing target.general_preferences
        attendees = list(RevelUser.objects.filter(id__in=attendee_ids).select_related("general_preferences"))

        # Users invited or attending = potential viewers. One UNION: an OR of two IN scans every user.
        invited_ids = EventInvitation.objects.filter(event=event).order_by().values_list("user_id", flat=True)
        viewers = list(RevelUser.objects.filter(id__in=attendee_ids.union(invited_ids)))

        flags = []

        AttendeeVisibilityFlag.objects.filter(event=event).delete()
        for viewer in viewers:
            for target in attendees:
                # O(1) visibility check using prefetched context
                visible = resolve_visibility_fast(viewer, target, context)
                flags.append(
                    AttendeeVisibilityFlag(
                        user=viewer,
                        target=target,
                        event=event,
                        is_visible=visible,
                    )
                )

        AttendeeVisibilityFlag.objects.bulk_create(
            flags,
            update_conflicts=True,
            update_fields=["is_visible"],
            unique_fields=["user", "event", "target"],
        )


def dispatch_attendee_rebuild(event_id: UUID | str, **log_ids: str) -> None:
    """Queue ``build_attendee_visibility_flags`` for one event after commit, independent of the other callbacks.

    A broker failure is logged as ``visibility_flags_dispatch_failed`` and does not fail the committed request or
    skip the later commit callbacks (#1575). The ``reconcile_attendee_counts`` sweep then rebuilds the event only
    when its live attendee count differs from ``attendee_count`` and a ticket or RSVP write stamped ``updated_at``
    in the sweep window. A lost rebuild that leaves the count unchanged stays until the next rebuild of the event.
    """
    event_id = str(event_id)
    on_commit_independent(
        functools.partial(build_attendee_visibility_flags.delay, event_id),
        "visibility_flags_dispatch_failed",
        event_id=event_id,
        **log_ids,
    )


def _token_event_id(token: str) -> UUID | None:
    """The event id carried by a guest confirmation token, or None if it can't be read."""
    try:
        payload = decode_jwt(
            token, verification_keys(), algorithms=[settings.JWT_ALGORITHM], audience=settings.JWT_AUDIENCE
        )
        return UUID(str(payload["event_id"]))
    except jwt.PyJWTError, KeyError, ValueError:
        return None


def _confirmation_org(organization_id: str | None, token: str) -> Organization | None:
    """The event's organization, loaded once for both the link origin and the sender.

    Producers keep calling the tasks with their pre-white-label arguments (so a rolling deploy,
    web before workers, never hands an old worker an argument it doesn't know), hence the
    organization is normally derived here from the confirmation token's event. An explicit
    ``organization_id`` (older callers, tests) wins.
    """
    orgs = Organization.objects.only(*SENDER_ORG_FIELDS)
    if organization_id:
        return orgs.filter(pk=organization_id).first()
    if (event_id := _token_event_id(token)) is None:
        return None
    return orgs.filter(events__id=event_id).first()


def _guest_language(email: str) -> str:
    """The guest user's stored language (set at RSVP/checkout), else the platform default.

    The tasks keep their signatures (rolling-deploy safety), so the language is resolved from the
    guest row looked up by email instead of being passed in.
    """
    return recipient_language(email)


def _tenant_sender(org: Organization | None, kind: str) -> dict[str, t.Any]:
    """``send_email`` sender kwargs for a white-label tenant org; empty (platform sender) otherwise (#1155).

    Carries the same ``Feedback-ID`` and org correlation the notification emails get. There is no
    delivery row for a guest mail, so ``X-Mailin-custom`` names only the organization.
    """
    if org is None or not is_white_label_tenant(org):
        return {}
    return {
        "from_email": org_from_address(org),
        "reply_to": org_reply_to(org),
        "headers": {"Feedback-ID": f"{org.slug}:{kind}:revel", "X-Mailin-custom": f"org:{org.id}"},
    }


# ignore_result: with CELERY_RESULT_EXTENDED the result row would store the one-time token (#1733).
@shared_task(name="events.tasks.send_guest_rsvp_confirmation", ignore_result=True)
def send_guest_rsvp_confirmation(email: str, token: str, event_name: str, organization_id: str | None = None) -> None:
    """Send RSVP confirmation email to guest user.

    Args:
        email: Guest user's email
        token: JWT confirmation token
        event_name: Name of the event
        organization_id: Optional override for the event's organization. Normally omitted: the
            organization is derived from the token's event, and the confirmation link and sender
            follow its custom domain when it has an active one (the platform otherwise)
    """
    site_settings = SiteSettings.get_solo()
    org = _confirmation_org(organization_id, token)
    org_id = str(org.id) if org else None
    logger.info("guest_rsvp_confirmation_sending", event_name=event_name, organization_id=org_id)
    confirmation_link = frontend_base_url_for(org) + f"/events/confirm-action?token={token}"
    ctx = {
        "confirmation_link": confirmation_link,
        "event_name": event_name,
        "frontend_base_url": site_settings.frontend_base_url,
        "link_hours": int(GUEST_TOKEN_LIFETIME.total_seconds() // 3600),
    }
    with translation.override(_guest_language(email)):
        subject = _("Confirm your RSVP to %(event_name)s") % {"event_name": event_name}
        body = render_plain_text("events/emails/guest_rsvp_confirmation_body.txt", ctx)
        html_body = render_to_string("events/emails/guest_rsvp_confirmation_body.html", ctx)
    send_email(
        to=email, subject=subject, body=body, html_body=html_body, **_tenant_sender(org, "guest_rsvp_confirmation")
    )
    logger.info("guest_rsvp_confirmation_sent", organization_id=org_id)


# ignore_result: with CELERY_RESULT_EXTENDED the result row would store the one-time token (#1733).
@shared_task(name="events.tasks.send_guest_ticket_confirmation", ignore_result=True)
def send_guest_ticket_confirmation(
    email: str, token: str, event_name: str, tier_name: str, organization_id: str | None = None
) -> None:
    """Send ticket purchase confirmation email to guest user.

    Sent for every cart that the guest confirms first (see ``GuestTicketJWTPayloadSchema``).

    Args:
        email: Guest user's email
        token: JWT confirmation token
        event_name: Name of the event
        tier_name: Name of the ticket tier
        organization_id: Optional override for the event's organization. Normally omitted: the
            organization is derived from the token's event, and the confirmation link and sender
            follow its custom domain when it has an active one (the platform otherwise)
    """
    site_settings = SiteSettings.get_solo()
    org = _confirmation_org(organization_id, token)
    org_id = str(org.id) if org else None
    logger.info("guest_ticket_confirmation_sending", event_name=event_name, tier_name=tier_name, organization_id=org_id)
    confirmation_link = frontend_base_url_for(org) + f"/events/confirm-action?token={token}"
    ctx = {
        "confirmation_link": confirmation_link,
        "event_name": event_name,
        "tier_name": tier_name,
        "frontend_base_url": site_settings.frontend_base_url,
        "link_hours": int(GUEST_TOKEN_LIFETIME.total_seconds() // 3600),
    }
    with translation.override(_guest_language(email)):
        subject = _("Confirm your ticket for %(event_name)s") % {"event_name": event_name}
        body = render_plain_text("events/emails/guest_ticket_confirmation_body.txt", ctx)
        html_body = render_to_string("events/emails/guest_ticket_confirmation_body.html", ctx)
    send_email(
        to=email, subject=subject, body=body, html_body=html_body, **_tenant_sender(org, "guest_ticket_confirmation")
    )
    logger.info("guest_ticket_confirmation_sent", organization_id=org_id)
