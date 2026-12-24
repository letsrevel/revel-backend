"""The waitlist after a ban or an ended membership: the place goes to the next person who can attend."""

import typing as t
from datetime import timedelta
from unittest import mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import RevelUser
from conftest import RevelUserFactory
from events.models import (
    Blacklist,
    Event,
    EventInvitation,
    EventRSVP,
    EventWaitList,
    Organization,
    OrganizationMember,
    OrganizationStaff,
    WaitlistOffer,
)
from events.service.waitlist_service import _clear_shut_out_from_waitlists, process_waitlist_for_event
from events.tests.access_helpers import call, client_for, make_event, set_member_status
from notifications.enums import NotificationType
from notifications.signals import notification_requested

pytestmark = pytest.mark.django_db

Commit = t.Callable[..., t.ContextManager[t.Any]]
OfferStatus = WaitlistOffer.WaitlistOfferStatus
MemberStatus = OrganizationMember.MembershipStatus


def _waitlist_event(organization: Organization, **fields: t.Any) -> Event:
    """An event with one place, offered to one person at a time."""
    defaults: dict[str, t.Any] = {
        "max_attendees": 1,
        "waitlist_open": True,
        "waitlist_time_window": timedelta(hours=2),
        "waitlist_batch_size": 1,
    }
    return make_event(organization, **{**defaults, **fields})


def _queue(event: Event, *users: RevelUser) -> None:
    for user in users:
        EventWaitList.objects.create(event=event, user=user)


def _offered(event: Event) -> set[t.Any]:
    return set(WaitlistOffer.objects.filter(event=event, status=OfferStatus.PENDING).values_list("user_id", flat=True))


@pytest.fixture(params=["blacklist_email", "blacklist_unverified_email", "member_page"])
def ban(
    request: pytest.FixtureRequest,
    organization: Organization,
    organization_owner_user: RevelUser,
    django_capture_on_commit_callbacks: Commit,
) -> t.Callable[[RevelUser], None]:
    """Ban a person through the organizer's own routes, commit callbacks included."""

    def do_ban(user: RevelUser) -> None:
        if request.param == "member_page":
            OrganizationMember.objects.get_or_create(organization=organization, user=user)
        else:
            RevelUser.objects.filter(pk=user.pk).update(email_verified=request.param == "blacklist_email")
        with django_capture_on_commit_callbacks(execute=True):
            if request.param == "member_page":
                set_member_status(organization_owner_user, organization, user, "banned")
                return
            response = call(
                client_for(organization_owner_user),
                "POST",
                "create_blacklist_entry",
                {"email": user.email},
                slug=organization.slug,
            )
            assert response.status_code in (200, 201), response.content

    return do_ban


def test_ban_moves_the_place_to_the_next_person(
    organization: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    ban: t.Callable[[RevelUser], None],
) -> None:
    event = _waitlist_event(organization)
    _queue(event, nonmember_user, public_user)
    process_waitlist_for_event(event.pk)
    assert _offered(event) == {nonmember_user.pk}

    ban(nonmember_user)

    assert not EventWaitList.objects.filter(user=nonmember_user).exists()
    assert WaitlistOffer.objects.get(user=nonmember_user).status == OfferStatus.EXPIRED
    # The commit callbacks of the ban ran the waitlist: nothing else has to start it.
    assert _offered(event) == {public_user.pk}
    response = call(client_for(public_user), "POST", "rsvp_event", event_id=event.pk, answer="yes")
    assert response.status_code == 200, response.content


def test_ban_clears_every_waitlist_of_this_organization_only(
    organization: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    member_user: RevelUser,
    ban: t.Callable[[RevelUser], None],
) -> None:
    other = Organization.objects.create(name="Other", slug="other-org", owner=member_user)
    first, second, elsewhere = _waitlist_event(organization), _waitlist_event(organization), _waitlist_event(other)
    for event in (first, second, elsewhere):
        _queue(event, nonmember_user, public_user)

    ban(nonmember_user)

    assert set(EventWaitList.objects.filter(user=nonmember_user).values_list("event_id", flat=True)) == {elsewhere.pk}
    assert EventWaitList.objects.filter(user=public_user).count() == 3


def test_person_gets_an_offer_again_after_the_ban_is_lifted(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: Commit,
) -> None:
    event = _waitlist_event(organization)
    _queue(event, nonmember_user)
    process_waitlist_for_event(event.pk)
    owner = client_for(organization_owner_user)
    with django_capture_on_commit_callbacks(execute=True):
        call(owner, "POST", "create_blacklist_entry", {"email": nonmember_user.email}, slug=organization.slug)
    assert _offered(event) == set()
    taken = EventRSVP.objects.create(event=event, user=member_user, status=EventRSVP.RsvpStatus.YES)

    entry = Blacklist.objects.get()
    response = call(owner, "DELETE", "delete_blacklist_entry", slug=organization.slug, entry_id=entry.pk)
    assert response.status_code == 204, response.content
    joined = call(client_for(nonmember_user), "POST", "join_waitlist", event_id=event.pk)
    assert joined.status_code == 200, joined.content
    taken.delete()

    assert process_waitlist_for_event(event.pk).status == "ok"
    assert _offered(event) == {nonmember_user.pk}


@pytest.mark.parametrize("by", ["member_status", "blacklist"])
def test_the_run_skips_a_banned_person_when_the_cleanup_did_not_run(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    by: str,
) -> None:
    """Commit callbacks do not run in this test, so the entry and the offer of the banned person are still there."""
    event = _waitlist_event(organization)
    _queue(event, nonmember_user, public_user)
    process_waitlist_for_event(event.pk)
    assert _offered(event) == {nonmember_user.pk}
    if by == "member_status":
        OrganizationMember.objects.create(organization=organization, user=nonmember_user, status=MemberStatus.BANNED)
    else:
        Blacklist.objects.create(
            organization=organization, email=nonmember_user.email, created_by=organization_owner_user
        )
    assert EventWaitList.objects.filter(user=nonmember_user).exists()

    assert process_waitlist_for_event(event.pk).status == "ok"

    assert _offered(event) == {public_user.pk}
    assert set(EventWaitList.objects.values_list("user_id", flat=True)) == {public_user.pk}
    assert WaitlistOffer.objects.get(user=nonmember_user).status == OfferStatus.EXPIRED


@pytest.mark.parametrize("status", [MemberStatus.CANCELLED, MemberStatus.PAUSED, None])
def test_an_ended_membership_moves_the_place_to_the_next_member(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    member_user: RevelUser,
    public_user: RevelUser,
    status: str | None,
) -> None:
    event = _waitlist_event(organization, event_type=Event.EventType.MEMBERS_ONLY)
    member = OrganizationMember.objects.create(organization=organization, user=nonmember_user)
    OrganizationMember.objects.create(organization=organization, user=member_user)
    taken = EventRSVP.objects.create(event=event, user=public_user, status=EventRSVP.RsvpStatus.YES)
    for user in (nonmember_user, member_user):
        response = call(client_for(user), "POST", "join_waitlist", event_id=event.pk)
        assert response.status_code == 200, response.content
    if status is None:
        member.delete()
    else:
        set_member_status(organization_owner_user, organization, nonmember_user, status)
    taken.delete()

    process_waitlist_for_event(event.pk)

    assert _offered(event) == {member_user.pk}
    assert EventWaitList.objects.filter(event=event, user=nonmember_user).exists()


def test_a_person_who_joins_again_while_the_cleanup_waits_keeps_the_new_entry(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser
) -> None:
    event = _waitlist_event(organization)
    _queue(event, nonmember_user)
    ban = Blacklist.objects.create(
        organization=organization, email=nonmember_user.email, created_by=organization_owner_user
    )
    rejoined: list[EventWaitList] = []

    def lift_ban_before_the_event_lock(
        execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any
    ) -> t.Any:
        if not rejoined and "FOR UPDATE" in sql and 'FROM "events_event"' in sql:
            rejoined.append(EventWaitList(event=event, user=nonmember_user))
            ban.delete()
            EventWaitList.objects.filter(user=nonmember_user).delete()
            rejoined[0].save()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(lift_ban_before_the_event_lock):
        _clear_shut_out_from_waitlists(organization)

    assert rejoined
    assert list(EventWaitList.objects.filter(user=nonmember_user)) == rejoined


def test_an_offer_ends_as_expired_when_the_ban_commits_during_the_run(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser
) -> None:
    """EXPIRED, not REVOKED: the person can be selected again after the ban is lifted."""
    event = _waitlist_event(organization)
    _queue(event, nonmember_user)
    process_waitlist_for_event(event.pk)
    assert _offered(event) == {nonmember_user.pk}

    def ban_before_the_entries_are_read(
        execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any
    ) -> t.Any:
        if "events_eventwaitlist" in sql and not Blacklist.objects.exists():
            Blacklist.objects.bulk_create(
                [Blacklist(organization=organization, user=nonmember_user, created_by=organization_owner_user)]
            )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(ban_before_the_entries_are_read):
        process_waitlist_for_event(event.pk)

    assert not EventWaitList.objects.filter(user=nonmember_user).exists()
    assert WaitlistOffer.objects.get(user=nonmember_user).status == OfferStatus.EXPIRED


def test_an_offer_reactivated_during_a_ban_is_withdrawn(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    django_capture_on_commit_callbacks: Commit,
) -> None:
    """The person left the waitlist, so the cleanup of the ban itself finds nothing for them."""
    event = _waitlist_event(organization)
    offer = WaitlistOffer.objects.create(
        event=event, user=nonmember_user, status=OfferStatus.EXPIRED, expires_at=timezone.now(), batch_id=event.pk
    )

    def ban_before_the_offer_is_saved(
        execute: t.Callable[..., t.Any], sql: str, params: t.Any, many: bool, context: t.Any
    ) -> t.Any:
        if sql.startswith('UPDATE "events_waitlistoffer"') and not Blacklist.objects.exists():
            # bulk_create runs no signals: this is another request, whose own cleanup is already done.
            Blacklist.objects.bulk_create(
                [Blacklist(organization=organization, user=nonmember_user, created_by=organization_owner_user)]
            )
        return execute(sql, params, many, context)

    with (
        django_capture_on_commit_callbacks(execute=True),
        connection.execute_wrapper(ban_before_the_offer_is_saved),
    ):
        response = call(
            client_for(organization_owner_user),
            "POST",
            "reactivate_waitlist_offer",
            event_id=event.pk,
            offer_id=offer.pk,
        )

    assert response.status_code == 200, response.content
    assert Blacklist.objects.exists()
    offer.refresh_from_db()
    assert offer.status == OfferStatus.EXPIRED


def test_nobody_able_to_attend_leaves_the_place_free_for_everybody(
    organization: Organization, nonmember_user: RevelUser, member_user: RevelUser
) -> None:
    event = _waitlist_event(organization, event_type=Event.EventType.MEMBERS_ONLY)
    member = OrganizationMember.objects.create(organization=organization, user=nonmember_user)
    OrganizationMember.objects.create(organization=organization, user=member_user)
    _queue(event, nonmember_user)
    process_waitlist_for_event(event.pk)
    assert _offered(event) == {nonmember_user.pk}
    member.status = MemberStatus.CANCELLED
    member.save()

    assert process_waitlist_for_event(event.pk).status == "no_eligible_users"

    assert _offered(event) == set()
    response = call(client_for(member_user), "POST", "rsvp_event", event_id=event.pk, answer="yes")
    assert response.status_code == 200, response.content


def test_exemptions_of_the_gates_apply_to_the_run(
    organization: Organization,
    organization_owner_user: RevelUser,
    organization_staff_user: RevelUser,
    nonmember_user: RevelUser,
    public_user: RevelUser,
) -> None:
    OrganizationStaff.objects.create(organization=organization, user=organization_staff_user)
    members_only = _waitlist_event(
        organization, event_type=Event.EventType.MEMBERS_ONLY, max_attendees=9, waitlist_batch_size=0
    )
    private = _waitlist_event(organization, event_type=Event.EventType.PRIVATE, max_attendees=9, waitlist_batch_size=0)
    EventInvitation.objects.create(event=members_only, user=nonmember_user, waives_membership_required=True)
    EventInvitation.objects.create(event=members_only, user=public_user, waives_membership_required=False)
    EventInvitation.objects.create(event=private, user=nonmember_user)
    for event in (members_only, private):
        _queue(event, organization_owner_user, organization_staff_user, nonmember_user, public_user)
        process_waitlist_for_event(event.pk)
        assert _offered(event) == {organization_owner_user.pk, organization_staff_user.pk, nonmember_user.pk}


@pytest.mark.parametrize(
    ("here", "elsewhere", "selected"),
    [
        (OfferStatus.EXPIRED, OfferStatus.PENDING, True),
        (OfferStatus.EXPIRED, OfferStatus.REVOKED, True),
        (OfferStatus.PENDING, OfferStatus.EXPIRED, False),
        (OfferStatus.REVOKED, OfferStatus.EXPIRED, False),
    ],
)
def test_only_the_offers_of_this_event_count(
    organization: Organization, nonmember_user: RevelUser, here: str, elsewhere: str, selected: bool
) -> None:
    event, other = _waitlist_event(organization, max_attendees=5), _waitlist_event(organization)
    _queue(event, nonmember_user)
    for offer_event, status in ((event, here), (other, elsewhere)):
        WaitlistOffer.objects.create(
            event=offer_event,
            user=nonmember_user,
            status=status,
            expires_at=timezone.now() + timedelta(hours=1),
            batch_id=offer_event.pk,
        )

    assert process_waitlist_for_event(event.pk).status == ("ok" if selected else "no_eligible_users")


def test_query_count_does_not_grow_with_the_queue(
    organization: Organization, revel_user_factory: RevelUserFactory
) -> None:
    def run(size: int) -> int:
        event = _waitlist_event(organization, event_type=Event.EventType.MEMBERS_ONLY)
        users = [revel_user_factory() for _ in range(size)]
        for index, user in enumerate(users):
            status = MemberStatus.ACTIVE if index == size - 1 else MemberStatus.CANCELLED
            OrganizationMember.objects.create(organization=organization, user=user, status=status)
        _queue(event, *users)
        with CaptureQueriesContext(connection) as queries:
            assert process_waitlist_for_event(event.pk).offers_created == 1
        return len(queries)

    assert run(2) == run(20)


def test_spot_available_notice_goes_only_to_people_who_can_attend(
    organization: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    member_user: RevelUser,
    django_capture_on_commit_callbacks: Commit,
) -> None:
    event = _waitlist_event(organization, waitlist_time_window=None)
    _queue(event, nonmember_user, public_user)
    OrganizationMember.objects.create(organization=organization, user=nonmember_user, status=MemberStatus.BANNED)
    EventRSVP.objects.create(event=event, user=member_user, status=EventRSVP.RsvpStatus.YES)

    with (
        mock.patch.object(notification_requested, "send") as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = call(client_for(member_user), "POST", "rsvp_event", event_id=event.pk, answer="no")
        assert response.status_code == 200, response.content

    notified = [
        sent.kwargs["user"]
        for sent in send.call_args_list
        if sent.kwargs["notification_type"] == NotificationType.WAITLIST_SPOT_AVAILABLE
    ]
    assert notified == [public_user]


@pytest.mark.parametrize("route", ["create", "reactivate"])
@pytest.mark.parametrize(
    ("event_type", "status", "invited", "detail"),
    [
        (Event.EventType.PUBLIC, MemberStatus.BANNED, True, "This person is banned by the organization."),
        (Event.EventType.MEMBERS_ONLY, MemberStatus.PAUSED, False, "Only members are allowed."),
        (Event.EventType.PRIVATE, MemberStatus.ACTIVE, False, "Requires invitation."),
        (Event.EventType.MEMBERS_ONLY, MemberStatus.ACTIVE, False, None),
        (Event.EventType.MEMBERS_ONLY, MemberStatus.PAUSED, True, None),
        (Event.EventType.PRIVATE, MemberStatus.CANCELLED, True, None),
    ],
)
def test_staff_can_offer_a_place_only_to_a_person_who_can_attend(
    organization: Organization,
    organization_owner_user: RevelUser,
    nonmember_user: RevelUser,
    route: str,
    event_type: str,
    status: str,
    invited: bool,
    detail: str | None,
) -> None:
    event = _waitlist_event(organization, event_type=event_type)
    entry = EventWaitList.objects.create(event=event, user=nonmember_user)
    offer = WaitlistOffer.objects.create(
        event=event, user=nonmember_user, status=OfferStatus.EXPIRED, expires_at=timezone.now(), batch_id=event.pk
    )
    OrganizationMember.objects.create(organization=organization, user=nonmember_user, status=status)
    if invited:
        EventInvitation.objects.create(event=event, user=nonmember_user, waives_membership_required=True)
    owner = client_for(organization_owner_user)

    if route == "create":
        response = call(owner, "POST", "create_waitlist_offer", {"waitlist_entry_id": str(entry.pk)}, event_id=event.pk)
    else:
        response = call(owner, "POST", "reactivate_waitlist_offer", event_id=event.pk, offer_id=offer.pk)

    if detail is None:
        assert response.status_code in (200, 201), response.content
        assert _offered(event) == {nonmember_user.pk}
        return
    assert response.status_code == 400
    assert response.json()["detail"] == detail
    assert _offered(event) == set()
