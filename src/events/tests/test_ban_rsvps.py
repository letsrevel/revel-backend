"""A ban ends the "yes" of the banned person on the upcoming RSVP events of the organization."""

import threading
import time
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    Event,
    EventRSVP,
    Organization,
    OrganizationMember,
    Ticket,
    TicketTier,
)
from events.service import ban_rsvps, blacklist_service, rsvp_admin_service
from events.service.event_manager import EventManager, UserIsIneligibleError
from events.service.event_manager.enums import Reasons
from events.service.organization_service.membership import update_member
from events.tasks import recover_blacklist_links
from events.utils.visibility import shut_out_user_ids
from notifications.enums import NotificationType
from notifications.models import Notification
from webhooks import catalog_org

pytestmark = pytest.mark.django_db

Commits = t.Callable[..., t.Any]
_YES, _NO, _MAYBE = EventRSVP.RsvpStatus.YES, EventRSVP.RsvpStatus.NO, EventRSVP.RsvpStatus.MAYBE
_BANNED = OrganizationMember.MembershipStatus.BANNED
_PHONE = "+436601112223"
_HOWS = ["account", "email", "member_page", "plain_entry"]


def _person(name: str, **fields: t.Any) -> RevelUser:
    return RevelUser.objects.create_user(username=f"{name}@example.com", email=f"{name}@example.com", **fields)


@pytest.fixture
def owner() -> RevelUser:
    return _person("owner")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Club", slug="club", owner=owner)


def _event(org: Organization, name: str, days: int = 7, **fields: t.Any) -> Event:
    start = timezone.now() + timedelta(days=days)
    fields.setdefault("status", Event.EventStatus.OPEN)
    fields.setdefault("requires_ticket", False)
    return Event.objects.create(
        organization=org,
        name=name,
        slug=name,
        start=start,
        end=start + timedelta(hours=2),
        visibility=Event.Visibility.PUBLIC,
        event_type=Event.EventType.PUBLIC,
        max_attendees=0,
        **fields,
    )


def _answer(event: Event, user: RevelUser, status: str = _YES, **fields: t.Any) -> EventRSVP:
    return EventRSVP.objects.create(event=event, user=user, status=status, **fields)


def _status(event: Event, user: RevelUser) -> str:
    return str(EventRSVP.objects.get(event=event, user=user).status)


def _ban(org: Organization, user: RevelUser, how: str) -> None:
    if how == "account":
        blacklist_service.add_to_blacklist(org, org.owner, user=user)
    elif how == "email":
        blacklist_service.add_to_blacklist(org, org.owner, email=user.email)
    elif how == "plain_entry":  # the Django admin saves the model
        Blacklist.objects.create(organization=org, email=user.email)
    else:
        member, _ = OrganizationMember.objects.get_or_create(organization=org, user=user)
        update_member(member, status=_BANNED, changed_by=org.owner)


@pytest.mark.parametrize("how", _HOWS)
def test_every_way_to_ban_ends_the_yes(
    org: Organization, how: str, django_capture_on_commit_callbacks: Commits
) -> None:
    banned, other = _person("ana", email_verified=True), _person("ben", email_verified=True)
    events = [
        _event(org, "open"),
        _event(org, "draft", status=Event.EventStatus.DRAFT),
        _event(org, "closed", status=Event.EventStatus.CLOSED),
    ]
    for event in events:
        _answer(event, banned, note="vegan", source=EventRSVP.Source.STAFF)
        _answer(event, other)

    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, how)

    for event in events:
        rsvp = EventRSVP.objects.get(event=event, user=banned)
        assert (rsvp.status, rsvp.note, rsvp.source) == (_NO, "vegan", EventRSVP.Source.STAFF)
        assert _status(event, other) == _YES


def test_what_a_ban_leaves_alone(org: Organization, django_capture_on_commit_callbacks: Commits) -> None:
    banned = _person("ana")
    elsewhere = Organization.objects.create(name="Other", slug="other", owner=_person("boss"))
    ticketed = _event(org, "ticketed", requires_ticket=True)
    tier = TicketTier.objects.create(event=ticketed, name="Free", payment_method=TicketTier.PaymentMethod.FREE)
    ticket = Ticket.objects.create(event=ticketed, tier=tier, user=banned, guest_name="Ana")
    kept = [
        _event(org, "past", days=-7),
        _event(org, "started", days=0),
        _event(org, "template", is_template=True, status=Event.EventStatus.DRAFT),
        _event(elsewhere, "away"),
        ticketed,
    ]
    for event in kept:
        _answer(event, banned)
    maybe = _event(org, "maybe")
    _answer(maybe, banned, _MAYBE)

    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, "email")

    assert [_status(event, banned) for event in kept] == [_YES] * len(kept)
    assert _status(maybe, banned) == _MAYBE
    ticket.refresh_from_db()
    assert ticket.status == Ticket.TicketStatus.ACTIVE


@pytest.mark.parametrize("identifier", ["guest_email", "phone"])
def test_an_entry_without_an_account_ends_the_yes_of_the_people_it_matches(
    org: Organization, identifier: str, django_capture_on_commit_callbacks: Commits
) -> None:
    if identifier == "guest_email":
        banned = _person("gus", guest=True)
    else:
        banned = _person("pia", phone_number=_PHONE)
    event = _event(org, "open")
    _answer(event, banned)

    with django_capture_on_commit_callbacks(execute=True):
        if identifier == "guest_email":
            entry = blacklist_service.add_to_blacklist(org, org.owner, email=banned.email)
        else:
            entry = blacklist_service.add_to_blacklist(org, org.owner, phone_number=_PHONE)

    assert entry.user is None
    assert _status(event, banned) == _NO


def test_the_owner_keeps_the_yes(org: Organization, django_capture_on_commit_callbacks: Commits) -> None:
    """Control: it passes without the change too."""
    event = _event(org, "open")
    _answer(event, org.owner)

    with django_capture_on_commit_callbacks(execute=True):
        blacklist_service.add_to_blacklist(org, org.owner, email=org.owner.email)

    assert _status(event, org.owner) == _YES


@pytest.mark.parametrize("how", _HOWS)
def test_only_the_people_of_a_new_ban_are_changed(
    org: Organization, how: str, django_capture_on_commit_callbacks: Commits
) -> None:
    """Staff can record a yes after a ban. Later saves and later bans of other people keep it."""
    banned, other = _person("ana", email_verified=True), _person("ben", email_verified=True)
    event = _event(org, "open")
    _answer(event, banned)
    _answer(event, other)
    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, how)
    with django_capture_on_commit_callbacks(execute=True):
        rsvp_admin_service.upsert_rsvp(event, banned, _YES, "")

    with django_capture_on_commit_callbacks(execute=True):
        # A membership that appears later is banned by the entry: a re-application, not a new ban.
        member, _ = OrganizationMember.objects.get_or_create(organization=org, user=banned)
    with django_capture_on_commit_callbacks(execute=True):
        member.refresh_from_db()
        member.save()
        if how != "plain_entry":  # that entry has no account yet, so this link would be its first
            blacklist_service.link_blacklist_entries_for_user(banned)
        _ban(org, other, how)

    member.refresh_from_db()
    assert member.status == _BANNED
    assert _status(event, banned) == _YES
    assert _status(event, other) == _NO


def test_an_account_linked_later_is_a_new_ban(org: Organization, django_capture_on_commit_callbacks: Commits) -> None:
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    _answer(event, banned)
    Blacklist.objects.bulk_create([Blacklist(organization=org, email=banned.email)])  # no signal, so not linked

    with django_capture_on_commit_callbacks(execute=True):
        assert blacklist_service.link_blacklist_entries_for_user(banned) == 1

    assert _status(event, banned) == _NO


def test_the_recovery_sweep_keeps_a_yes_that_staff_recorded_after_the_ban(
    org: Organization, django_capture_on_commit_callbacks: Commits
) -> None:
    """The entry matched the account from the start. The sweep only adds the link."""
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    _answer(event, banned)
    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, "plain_entry")
    assert _status(event, banned) == _NO
    with django_capture_on_commit_callbacks(execute=True):
        rsvp_admin_service.upsert_rsvp(event, banned, _YES, "")

    with django_capture_on_commit_callbacks(execute=True):
        assert recover_blacklist_links()["linked"] == 1

    assert _status(event, banned) == _YES


@pytest.mark.parametrize("typed_phone", [None, _PHONE])
def test_staff_add_that_links_an_entry_ends_the_yes(
    org: Organization, typed_phone: str | None, django_capture_on_commit_callbacks: Commits
) -> None:
    """The waiting entry gets the account. A newly typed phone number reaches its holder too."""
    banned = _person("ana", email_verified=True)
    holder = _person("pia", phone_number=_PHONE)
    event = _event(org, "open")
    _answer(event, banned)
    _answer(event, holder)
    Blacklist.objects.bulk_create([Blacklist(organization=org, email=banned.email)])

    with django_capture_on_commit_callbacks(execute=True):
        if typed_phone:
            blacklist_service.add_to_blacklist(org, org.owner, email=banned.email, phone_number=typed_phone)
        else:
            blacklist_service.add_to_blacklist(org, org.owner, user=banned)

    assert _status(event, banned) == _NO
    assert _status(event, holder) == (_NO if typed_phone else _YES)


@pytest.mark.parametrize("how", ["email", "member_page"])
def test_a_ban_lifted_before_the_task_runs_changes_nothing(
    org: Organization, how: str, django_capture_on_commit_callbacks: Commits
) -> None:
    """Control: it passes without the change too. It fails when the task does not read the ban again."""
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    _answer(event, banned)

    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, how)
        if how == "email":
            blacklist_service.remove_from_blacklist(Blacklist.objects.get(organization=org))
        else:
            member = OrganizationMember.objects.get(organization=org, user=banned)
            update_member(member, status=OrganizationMember.MembershipStatus.CANCELLED, changed_by=org.owner)

    assert _status(event, banned) == _YES


def test_a_ban_lifted_while_the_task_runs_changes_nothing(org: Organization) -> None:
    """The ban is lifted after the task's first read and before it takes the event locks."""
    banned = _person("ana")
    event = _event(org, "open")
    _answer(event, banned)
    Blacklist.objects.bulk_create([Blacklist(organization=org, user=banned)])
    read = shut_out_user_ids

    def read_then_lift(*args: t.Any) -> t.Any:
        found = read(*args)
        Blacklist.objects.filter(organization=org).delete()
        return found

    with patch.object(ban_rsvps, "shut_out_user_ids", side_effect=read_then_lift):
        assert ban_rsvps.end_yes_rsvps(org.pk, user_id=banned.pk) == 0

    assert _status(event, banned) == _YES


@pytest.mark.parametrize(
    ("change", "expected"), [({}, _NO), ({"start": timezone.now() - timedelta(hours=1)}, _YES)], ids=["same", "started"]
)
def test_an_event_that_starts_while_the_task_runs_keeps_the_yes(
    org: Organization, change: dict[str, t.Any], expected: str
) -> None:
    """The event is upcoming when the task lists it, and has started when the task holds its lock."""
    banned = _person("ana")
    event, other = _event(org, "open"), _event(org, "other")
    _answer(event, banned)
    _answer(other, banned)
    Blacklist.objects.bulk_create([Blacklist(organization=org, user=banned)])
    real = ban_rsvps._end_yes_rsvps_in

    def change_then_run(*args: t.Any) -> int:
        Event.objects.filter(pk=event.pk).update(**change)
        return real(*args)

    with (
        patch.object(ban_rsvps, "_end_yes_rsvps_in", side_effect=change_then_run),
        patch.object(ban_rsvps, "enqueue_waitlist_processing") as waitlist,
    ):
        ban_rsvps.end_yes_rsvps(org.pk, user_id=banned.pk)

    assert (_status(event, banned), _status(other, banned)) == (expected, _NO)
    assert {c.args[0] for c in waitlist.call_args_list} == ({event.pk, other.pk} if expected == _NO else {other.pk})


def test_staff_hear_of_it_once_and_the_banned_person_does_not(
    org: Organization, settings: t.Any, django_capture_on_commit_callbacks: Commits
) -> None:
    settings.WEBHOOKS_ORG_ENABLED = True
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    _answer(event, banned)
    theirs = Notification.objects.filter(user=banned).count()

    with patch("webhooks.service.org_events._safe_emit") as emit:
        with django_capture_on_commit_callbacks(execute=True):
            _ban(org, banned, "email")
        assert ban_rsvps.end_yes_rsvps(org.pk, user_id=banned.pk) == 0  # a second run finds nothing

    assert [c.args[0] for c in emit.call_args_list].count(catalog_org.RSVP_UPDATED) == 1
    notices = Notification.objects.filter(user=org.owner, notification_type=NotificationType.RSVP_UPDATED)
    assert notices.count() == 1
    assert Notification.objects.filter(user=banned).count() == theirs


def test_events_are_handled_in_chunks(org: Organization) -> None:
    """Every chunk is handled, and events without a yes add no query of their own."""
    banned = _person("ana")
    Blacklist.objects.bulk_create([Blacklist(organization=org, user=banned)])

    def queries() -> int:
        with CaptureQueriesContext(connection) as context:
            ban_rsvps.end_yes_rsvps(org.pk, user_id=banned.pk)
        return len(context)

    with patch.object(ban_rsvps, "EVENT_CHUNK_SIZE", 3):
        _event(org, "e0")
        one_event = queries()
        _event(org, "e1")
        _event(org, "e2")
        one_chunk = queries()
        for number in range(3, 9):
            _event(org, f"e{number}")
        three_chunks = queries()

        assert one_chunk == one_event
        per_chunk = (three_chunks - one_chunk) // 2
        assert 0 < per_chunk <= 10
        assert three_chunks == one_chunk + 2 * per_chunk

        for event in Event.objects.filter(organization=org):
            _answer(event, banned)
        assert ban_rsvps.end_yes_rsvps(org.pk, user_id=banned.pk) == 9


def test_rsvp_reads_the_ban_again_after_the_eligibility_check(
    org: Organization, django_capture_on_commit_callbacks: Commits
) -> None:
    """One session, no threads: eligibility is read, then the ban and its task run, then the RSVP writes."""
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    manager = EventManager(banned, event)  # reads the blacklist now
    with django_capture_on_commit_callbacks(execute=True):
        _ban(org, banned, "email")

    with pytest.raises(UserIsIneligibleError) as refused:
        manager.rsvp(_YES)

    assert refused.value.eligibility.reason_code == Reasons.BLACKLISTED.code
    assert not EventRSVP.objects.filter(event=event, user=banned).exists()


def _wait_for_a_blocked_event_lock(done: threading.Event) -> None:
    """Return when another session waits for a lock on the event table. ``done`` set first is a failure."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND query LIKE %s",
                ['%FROM "events_event"%FOR NO KEY UPDATE%'],
            )
            if cursor.fetchone()[0]:
                return
        assert not done.is_set(), "The task finished without waiting for the event lock."
        time.sleep(0.02)  # a poll interval; the condition above is the proof
    raise AssertionError("The task never waited for the event lock.")


@pytest.mark.django_db(transaction=True)
def test_a_yes_that_is_being_saved_when_the_task_starts_becomes_no(org: Organization) -> None:
    """Needs real commits: the RSVP and the task run in two sessions and meet on the event lock.

    The order: the RSVP writes its row and keeps its transaction open. Then the ban commits and its task starts.
    The RSVP commits only after Postgres reports that the task waits for the event lock.
    """
    banned = _person("ana", email_verified=True)
    event = _event(org, "open")
    written, release, ban_done = threading.Event(), threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def say_yes() -> None:
        try:
            with transaction.atomic():
                EventManager(banned, event).rsvp(_YES)
                written.set()
                assert release.wait(30)
        except BaseException as error:
            errors.append(error)
        finally:
            written.set()
            connection.close()

    def ban() -> None:
        try:
            _ban(org, banned, "email")
        except BaseException as error:
            errors.append(error)
        finally:
            ban_done.set()
            connection.close()

    rsvp_thread, ban_thread = threading.Thread(target=say_yes), threading.Thread(target=ban)
    rsvp_thread.start()
    assert written.wait(30)
    ban_thread.start()
    try:
        _wait_for_a_blocked_event_lock(ban_done)
        assert Blacklist.objects.filter(organization=org).exists()  # the ban has committed
    finally:
        release.set()
        rsvp_thread.join(30)
        ban_thread.join(30)

    assert errors == []
    assert _status(event, banned) == _NO
