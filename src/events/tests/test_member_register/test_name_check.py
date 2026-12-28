"""The name check: the register mark, the waiting link and what starts it again, and the staff request list.

``on_commit`` work (the queued link task, eager in tests) only runs inside
``django_capture_on_commit_callbacks(execute=True)``.
"""

import typing as t
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import (
    Blacklist,
    MembershipRecord,
    Organization,
    OrganizationMember,
    OrganizationMembershipRequest,
    OrganizationStaff,
    WhitelistRequest,
)
from events.service import blacklist_service, member_register_linking, whitelist_service
from events.service.member_register_linking import LinkOutcome, auto_link_records_for_user

from .conftest import RecordFactory, make_client

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
TYPED = "Marlowe Quillfeather"


@pytest.fixture
def entry(organization: Organization) -> Blacklist:
    """An entry that has only a name."""
    return Blacklist.objects.create(organization=organization, first_name="Marlowe", last_name="Quillfeather")


def _user(django_user_model: type[RevelUser], email: str = "pat@example.com", **extra: t.Any) -> RevelUser:
    fields: dict[str, t.Any] = {"first_name": "Marlow", "last_name": "Quillfeather", "email_verified": True, **extra}
    return django_user_model.objects.create_user(username=email, email=email, password="pw", **fields)


def _linked(record: MembershipRecord) -> bool:
    record.refresh_from_db()
    return record.user_id is not None


def _outcomes(user: RevelUser) -> list[LinkOutcome]:
    return [result.outcome for result in auto_link_records_for_user(user.pk)]


# ---- the link waits ----


@pytest.mark.parametrize("shape", ["open", "closed", "temporary"])
def test_the_link_waits_and_writes_and_sends_nothing(
    entry: Blacklist,
    organization: Organization,
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
    django_capture_on_commit_callbacks: t.Any,
    shape: str,
) -> None:
    extra: dict[str, t.Any] = {}
    if shape == "closed":
        extra = {
            "valid_until": "2026-02-01T00:00:00Z",
            "valid_from": "2026-01-01T00:00:00Z",
            "ended_reason": "cancelled",
        }
    elif shape == "temporary":
        extra = {"kind": MembershipRecord.Kind.TEMPORARY}
    record = make_record(**extra)
    user = _user(django_user_model)
    before = record.updated_at

    with patch("notifications.signals.notification_requested.send") as send:
        with django_capture_on_commit_callbacks(execute=True):
            outcomes = _outcomes(user)

    assert outcomes == [LinkOutcome.NAME_CHECK]
    record.refresh_from_db()
    assert (record.user_id, record.duplicate_claimant_id, record.updated_at) == (None, None, before)
    assert not OrganizationMember.objects.filter(organization=organization, user=user).exists()
    send.assert_not_called()


def test_an_active_member_does_not_wait(
    entry: Blacklist, organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    """Control: passes with and without the check."""
    user = _user(django_user_model)
    OrganizationMember.objects.create(organization=organization, user=user, status=Status.ACTIVE)
    record = make_record(
        valid_until="2026-02-01T00:00:00Z", valid_from="2026-01-01T00:00:00Z", ended_reason="cancelled"
    )

    assert _outcomes(user) == [LinkOutcome.LINKED]
    assert _linked(record)


@pytest.mark.parametrize("role", ["owner", "staff"])
def test_the_owner_and_staff_do_not_wait(
    entry: Blacklist,
    organization: Organization,
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
    role: str,
) -> None:
    """No page asks them to verify, so a waiting link would wait forever."""
    user = _user(django_user_model)
    if role == "owner":
        Organization.objects.filter(pk=organization.pk).update(owner=user)
    else:
        OrganizationStaff.objects.create(organization=organization, user=user)
    record = make_record()

    assert _outcomes(user) == [LinkOutcome.LINKED]
    assert _linked(record)


def test_becoming_staff_links(
    entry: Blacklist,
    organization: Organization,
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    record, user = make_record(), _user(django_user_model)
    assert _outcomes(user) == [LinkOutcome.NAME_CHECK]

    with django_capture_on_commit_callbacks(execute=True):
        OrganizationStaff.objects.create(organization=organization, user=user)

    assert _linked(record)


def test_a_paused_member_waits(
    entry: Blacklist, organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    user = _user(django_user_model)
    OrganizationMember.objects.create(organization=organization, user=user, status=Status.PAUSED)
    make_record(valid_until="2026-02-01T00:00:00Z", valid_from="2026-01-01T00:00:00Z", ended_reason="cancelled")

    assert _outcomes(user) == [LinkOutcome.NAME_CHECK]


def test_an_invitation_claim_links_without_the_check(
    entry: Blacklist, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    """Control: passes with and without the check."""
    record = make_record(invite_token="tok-name")
    result = member_register_linking.claim_invite("tok-name", _user(django_user_model))

    assert result is not None and result.outcome == LinkOutcome.LINKED
    assert _linked(record)


def test_an_entry_of_another_organization_does_not_matter(
    organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    """Control: passes with and without the check."""
    owner = _user(django_user_model, "other-owner@example.com", first_name="Olive", last_name="Owner")
    other = Organization.objects.create(name="Other", slug="other-org", owner=owner)
    Blacklist.objects.create(organization=other, first_name="Marlowe", last_name="Quillfeather")
    make_record()

    assert _outcomes(_user(django_user_model)) == [LinkOutcome.LINKED]


def test_adoption_of_a_new_member_has_no_name_check(
    entry: Blacklist, organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    """Pins that a person who is a member already gets their entry. Control: passes with and without the check."""
    record = make_record()
    user = _user(django_user_model)

    OrganizationMember.objects.create(organization=organization, user=user, tier=record.tier)

    record.refresh_from_db()
    assert record.user_id == user.pk


# ---- what starts the link again ----


@pytest.fixture
def waiting(
    entry: Blacklist, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> tuple[RevelUser, MembershipRecord]:
    """A verified account whose register entry waits for the name check."""
    user = _user(django_user_model)
    record = make_record()
    assert _outcomes(user) == [LinkOutcome.NAME_CHECK]
    return user, record


def test_approving_the_verification_links(
    entry: Blacklist,
    organization: Organization,
    waiting: tuple[RevelUser, MembershipRecord],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    user, record = waiting
    request = whitelist_service.create_whitelist_request(user, organization, [entry])

    with django_capture_on_commit_callbacks(execute=True):
        whitelist_service.approve_whitelist_request(request, organization.owner)

    assert _linked(record)
    assert record.user_id == user.pk


def test_removing_the_entry_links(
    entry: Blacklist, waiting: tuple[RevelUser, MembershipRecord], django_capture_on_commit_callbacks: t.Any
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        blacklist_service.remove_from_blacklist(entry)

    assert _linked(waiting[1])


def test_renaming_the_entry_links(
    entry: Blacklist, waiting: tuple[RevelUser, MembershipRecord], django_capture_on_commit_callbacks: t.Any
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        blacklist_service.update_blacklist_entry(entry, first_name="Zebedee", last_name="Ironmonger")

    assert _linked(waiting[1])


@pytest.mark.parametrize("by", ["registration", "staff"])
def test_linking_the_entry_to_its_account_links_the_others(
    entry: Blacklist,
    organization: Organization,
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
    django_capture_on_commit_callbacks: t.Any,
    by: str,
) -> None:
    """An entry with an account matches no other name, so the person who waited is linked."""
    record, user = make_record(), _user(django_user_model)
    assert _outcomes(user) == [LinkOutcome.NAME_CHECK]
    Blacklist.objects.filter(pk=entry.pk).update(email="other@example.com")

    with django_capture_on_commit_callbacks(execute=True):
        other = _user(django_user_model, "other@example.com", email_verified=by == "registration")
        if by == "staff":
            RevelUser.objects.filter(pk=other.pk).update(email_verified=True)
            blacklist_service.add_to_blacklist(organization, organization.owner, email="other@example.com")

    entry.refresh_from_db()
    assert entry.user_id == other.pk
    assert _linked(record)
    assert record.user_id == user.pk


def test_removing_an_entry_queues_only_the_matching_accounts_that_the_register_names(
    entry: Blacklist,
    waiting: tuple[RevelUser, MembershipRecord],
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    _user(django_user_model, "ana@example.com", first_name="Ana", last_name="Unrelated")
    make_record(email="ana@example.com", full_name="Ana Unrelated")
    _user(django_user_model, "stranger@example.com")  # the name matches, but no entry has this address

    with patch("events.tasks.member_register.auto_link_member_records.delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            blacklist_service.remove_from_blacklist(entry)

    delay.assert_called_once_with(str(waiting[0].pk))


def test_changing_the_name_of_the_account_links(
    waiting: tuple[RevelUser, MembershipRecord], django_capture_on_commit_callbacks: t.Any
) -> None:
    user, record = waiting

    with django_capture_on_commit_callbacks(execute=True):
        user.first_name, user.last_name = "Zebedee", "Ironmonger"
        user.save(update_fields=["first_name", "last_name"])

    assert _linked(record)


def test_saving_the_same_name_queues_nothing(
    waiting: tuple[RevelUser, MembershipRecord], django_capture_on_commit_callbacks: t.Any
) -> None:
    """Control for the guard: passes with and without the name trigger."""
    user, _record = waiting

    with patch("events.signals.user.auto_link_member_records.delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            user.save(update_fields=["first_name"])

    delay.assert_not_called()


# ---- the mark on the register entry ----


def _list(organization: Organization) -> list[dict[str, t.Any]]:
    url = reverse("api:list_member_register", kwargs={"slug": organization.slug})
    response = make_client(organization.owner).get(url)
    assert response.status_code == 200, response.content
    return t.cast(list[dict[str, t.Any]], response.json()["results"])


def _detail(organization: Organization, record: MembershipRecord) -> dict[str, t.Any]:
    url = reverse("api:get_member_register_record", kwargs={"slug": organization.slug, "record_id": record.pk})
    response = make_client(organization.owner).get(url)
    assert response.status_code == 200, response.content
    return t.cast(dict[str, t.Any], response.json())


def test_the_mark_follows_the_typed_name(
    entry: Blacklist, organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    similar = make_record(full_name=TYPED, email="a@example.com")
    unmarked = [
        make_record(full_name="Ana Unrelated", email="b@example.com"),
        make_record(full_name=TYPED, email=""),
        make_record(
            full_name=TYPED,
            email="c@example.com",
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2026-02-01T00:00:00Z",
            ended_reason="revoked",
        ),
        make_record(
            full_name=TYPED,
            email="d@example.com",
            merged_into=similar,
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2026-02-01T00:00:00Z",
            ended_reason="removed",
        ),
        make_record(full_name=TYPED, email="e@example.com", user=_user(django_user_model, "e@example.com")),
    ]

    marks = {row["id"]: row["name_check_pending"] for row in _list(organization)}

    assert marks[str(similar.pk)] is True
    assert _detail(organization, similar)["name_check_pending"] is True
    for record in unmarked:
        assert _detail(organization, record)["name_check_pending"] is False, record.email


@pytest.mark.parametrize("field", ["first_name", "last_name", "preferred_name"])
def test_the_mark_matches_an_entry_that_has_one_name(
    organization: Organization, make_record: RecordFactory, field: str
) -> None:
    """An entry with only one name keeps the link of a person waiting, so the register entry shows it."""
    name = "Marlowe" if field == "first_name" else "Quillfeather"
    Blacklist.objects.create(organization=organization, **{field: name})
    similar = make_record(full_name=TYPED, email="a@example.com")
    other = make_record(full_name="Ana Unrelated", email="b@example.com")

    assert _detail(organization, similar)["name_check_pending"] is True
    assert _detail(organization, other)["name_check_pending"] is False


def test_the_mark_does_not_depend_on_an_account(
    entry: Blacklist,
    organization: Organization,
    make_record: RecordFactory,
    django_user_model: type[RevelUser],
) -> None:
    similar = make_record(full_name=TYPED, email="a@example.com")
    plain = make_record(full_name="Ana Unrelated", email="b@example.com")
    details = [_detail(organization, similar), _detail(organization, plain)]
    listed = _list(organization)
    assert [row["name_check_pending"] for row in details] == [True, False]

    _user(django_user_model, "a@example.com", first_name="Zebedee", last_name="Ironmonger")
    cleared = _user(django_user_model, "b@example.com")
    WhitelistRequest.objects.create(organization=organization, user=cleared, status=WhitelistRequest.Status.APPROVED)

    assert [_detail(organization, similar), _detail(organization, plain)] == details
    assert _list(organization) == listed


def _queries(call: t.Callable[[], t.Any]) -> tuple[int, t.Any]:
    with CaptureQueriesContext(connection) as context:
        result = call()
    return len(context.captured_queries), result


def test_the_register_list_loads_the_entries_once(
    entry: Blacklist, organization: Organization, make_record: RecordFactory
) -> None:
    for index in range(2):
        make_record(full_name=TYPED, email=f"{index}@example.com")
    two, rows = _queries(lambda: _list(organization))
    assert [row["name_check_pending"] for row in rows] == [True] * 2
    for index in range(2, 6):
        make_record(full_name=TYPED, email=f"{index}@example.com")

    six, rows = _queries(lambda: _list(organization))

    assert [row["name_check_pending"] for row in rows] == [True] * 6
    assert six == two


def test_register_matches_and_possible_duplicates_carry_the_mark(
    entry: Blacklist, organization: Organization, make_record: RecordFactory, django_user_model: type[RevelUser]
) -> None:
    applicant = _user(django_user_model)
    request = OrganizationMembershipRequest.objects.create(organization=organization, user=applicant)
    make_record(full_name=TYPED, email="pat@example.com")
    member = _user(django_user_model, "m@example.com", first_name="Marlowe")
    make_record(full_name=TYPED, email="m@example.com", user=member)
    client = make_client(organization.owner)

    matches = client.get(
        reverse(
            "api:list_membership_request_register_matches",
            kwargs={"slug": organization.slug, "request_id": request.pk},
        )
    ).json()
    pairs = client.get(
        reverse("api:list_member_register_possible_duplicates", kwargs={"slug": organization.slug})
    ).json()

    assert [match["record"]["name_check_pending"] for match in matches] == [True]
    assert [(p["unlinked"]["name_check_pending"], p["linked"]["name_check_pending"]) for p in pairs] == [(True, False)]


# ---- the staff list of membership requests ----


def _requests(organization: Organization) -> list[dict[str, t.Any]]:
    url = reverse("api:list_membership_requests", kwargs={"slug": organization.slug})
    response = make_client(organization.owner).get(url)
    assert response.status_code == 200, response.content
    return t.cast(list[dict[str, t.Any]], response.json()["results"])


def _request(organization: Organization, user: RevelUser, **extra: t.Any) -> OrganizationMembershipRequest:
    return OrganizationMembershipRequest.objects.create(organization=organization, user=user, **extra)


def test_a_cleared_applicant_and_a_decided_request_show_nothing(
    entry: Blacklist, organization: Organization, django_user_model: type[RevelUser]
) -> None:
    cleared = _user(django_user_model, "cleared@example.com")
    WhitelistRequest.objects.create(organization=organization, user=cleared, status=WhitelistRequest.Status.APPROVED)
    rejected = _user(django_user_model, "rejected@example.com")
    waiting_user = _user(django_user_model, "waiting@example.com")
    WhitelistRequest.objects.create(organization=organization, user=waiting_user)  # pending: still shown
    _request(organization, cleared)
    _request(organization, rejected, status=OrganizationMembershipRequest.Status.REJECTED)
    _request(organization, waiting_user)

    seen = {row["user"]["id"]: len(row["similar_blacklist_entries"]) for row in _requests(organization)}

    assert seen == {str(cleared.pk): 0, str(rejected.pk): 0, str(waiting_user.pk): 1}


def test_the_request_list_loads_the_entries_once(
    entry: Blacklist, organization: Organization, django_user_model: type[RevelUser]
) -> None:
    for index in range(2):
        _request(organization, _user(django_user_model, f"{index}@example.com"))
    two, rows = _queries(lambda: _requests(organization))
    assert [len(row["similar_blacklist_entries"]) for row in rows] == [1] * 2
    for index in range(2, 6):
        _request(organization, _user(django_user_model, f"{index}@example.com"))

    six, rows = _queries(lambda: _requests(organization))

    assert [len(row["similar_blacklist_entries"]) for row in rows] == [1] * 6
    assert six == two


def test_the_applicant_does_not_receive_the_similar_names(
    entry: Blacklist, organization: Organization, django_user_model: type[RevelUser]
) -> None:
    """The field is in the staff list only."""
    organization.accept_membership_requests = True
    organization.visibility = Organization.Visibility.PUBLIC
    organization.save(update_fields=["accept_membership_requests", "visibility"])
    applicant = _user(django_user_model)
    url = reverse("api:create_membership_request", kwargs={"slug": organization.slug})

    response = make_client(applicant).post(url, data="{}", content_type="application/json")

    assert response.status_code == 200, response.content
    assert "similar_blacklist_entries" not in response.json()
