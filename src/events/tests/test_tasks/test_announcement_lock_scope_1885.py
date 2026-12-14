"""Announcement row locks must not lock the organization row (#1885).

``select_related("organization")`` plus a bare ``select_for_update()`` locks both tables. The lock order
(TicketTier -> Organization -> ...) makes that a deadlock risk against flows that lock the organization first.
Each call site only reads the organization, so it locks ``of=("self",)``. The tests check the SQL of the lock query.
"""

import datetime as dt
import typing as t

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from conftest import RevelUserFactory
from events.models import Announcement, Event, Organization
from events.service import announcement_service
from events.tasks import resend_announcements_to_new_signups, send_scheduled_announcements

pytestmark = pytest.mark.django_db


@pytest.fixture
def org(revel_user_factory: RevelUserFactory) -> Organization:
    owner = revel_user_factory(username="lockscope_owner")
    return Organization.objects.create(name="Lock Scope Org", slug="lock-scope-org", owner=owner)


@pytest.fixture
def event(org: Organization) -> Event:
    return Event.objects.create(
        organization=org,
        name="Lock Scope Event",
        slug="lock-scope-event",
        event_type=Event.EventType.PUBLIC,
        visibility=Event.Visibility.PUBLIC,
        status=Event.EventStatus.OPEN,
        start=timezone.now() + dt.timedelta(days=2),
        end=timezone.now() + dt.timedelta(days=2, hours=3),
    )


def _make(org: Organization, status: Announcement.AnnouncementStatus, **extra: t.Any) -> Announcement:
    return Announcement.objects.create(
        organization=org, title="t", body="b", created_by=org.owner, status=status, **extra
    )


def _assert_only_announcement_locked(ctx: CaptureQueriesContext) -> None:
    locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"] and "events_announcement" in q["sql"]]
    assert locks, "expected an announcement lock query"
    for sql in locks:
        assert 'FOR UPDATE OF "events_announcement"' in sql, sql
        assert "events_organization" not in sql.split("FOR UPDATE", 1)[1], sql


def test_scheduled_sweep_locks_only_announcement(org: Organization) -> None:
    _make(
        org,
        Announcement.AnnouncementStatus.SCHEDULED,
        scheduled_at=timezone.now() + dt.timedelta(hours=1),
    )
    with CaptureQueriesContext(connection) as ctx:
        send_scheduled_announcements()
    _assert_only_announcement_locked(ctx)


def test_resend_sweep_locks_only_announcement(org: Organization, event: Event) -> None:
    _make(
        org,
        Announcement.AnnouncementStatus.SENT,
        event=event,
        resend_to_new_signups=True,
        sent_at=timezone.now(),
    )
    with CaptureQueriesContext(connection) as ctx:
        resend_announcements_to_new_signups()
    _assert_only_announcement_locked(ctx)


def test_send_announcement_locks_only_announcement(org: Organization) -> None:
    ann = _make(org, Announcement.AnnouncementStatus.DRAFT)
    with CaptureQueriesContext(connection) as ctx:
        announcement_service.send_announcement(ann)
    _assert_only_announcement_locked(ctx)


def test_resend_to_new_recipients_locks_only_announcement(org: Organization, event: Event) -> None:
    ann = _make(
        org, Announcement.AnnouncementStatus.SENT, event=event, resend_to_new_signups=True, sent_at=timezone.now()
    )
    with CaptureQueriesContext(connection) as ctx:
        announcement_service.resend_to_new_recipients(ann)
    _assert_only_announcement_locked(ctx)
