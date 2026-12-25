"""Banning a staff member on the member page follows the blacklist rule: owner only, and the staff role ends."""

import typing as t

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import RevelUser
from events.models import Organization, OrganizationMember, OrganizationStaff, OrganizationToken
from events.tests.access_helpers import call, client_for, give_ticket, make_event, make_free_tier, set_member_status

pytestmark = pytest.mark.django_db

Status = OrganizationMember.MembershipStatus
OWNER_ONLY = "Only the organization owner can blacklist a staff member."


@pytest.fixture
def staff_member(organization: Organization, nonmember_user: RevelUser) -> OrganizationMember:
    """A person who is both a member and staff."""
    OrganizationStaff.objects.create(organization=organization, user=nonmember_user)
    return OrganizationMember.objects.create(organization=organization, user=nonmember_user)


@pytest.fixture
def manager(organization: Organization, organization_staff_user: RevelUser) -> RevelUser:
    """Another staff member, who can manage members."""
    staff = OrganizationStaff.objects.create(organization=organization, user=organization_staff_user)
    staff.permissions["default"]["manage_members"] = True
    staff.save()
    return organization_staff_user


def _put(actor: RevelUser, member: OrganizationMember, status: str) -> t.Any:
    return call(
        client_for(actor),
        "PUT",
        "update_organization_member",
        {"status": status},
        slug=member.organization.slug,
        user_id=member.user_id,
    )


def _is_staff(user: RevelUser) -> bool:
    return OrganizationStaff.objects.filter(user=user).exists()


def test_owner_bans_a_staff_member_who_loses_the_staff_role(
    organization: Organization, organization_owner_user: RevelUser, staff_member: OrganizationMember
) -> None:
    event = make_event(organization)
    give_ticket(make_free_tier(event), staff_member.user)

    response = _put(organization_owner_user, staff_member, "banned")

    assert response.status_code == 200, response.content
    assert not _is_staff(staff_member.user)
    rsvp = call(client_for(staff_member.user), "POST", "rsvp_event", event_id=event.pk, answer="yes")
    assert (rsvp.status_code, rsvp.json()["reason_code"]) == (400, "blacklisted")


def test_another_staff_member_cannot_ban_a_staff_member(manager: RevelUser, staff_member: OrganizationMember) -> None:
    response = _put(manager, staff_member, "banned")

    assert (response.status_code, response.json()["detail"]) == (403, OWNER_ONLY)
    staff_member.refresh_from_db()
    assert staff_member.status == Status.ACTIVE
    assert _is_staff(staff_member.user)


def test_a_manager_can_ban_a_plain_member_and_pause_a_staff_member(
    organization: Organization, manager: RevelUser, member_user: RevelUser, staff_member: OrganizationMember
) -> None:
    plain = OrganizationMember.objects.create(organization=organization, user=member_user)

    assert _put(manager, plain, "banned").status_code == 200
    assert _put(manager, staff_member, "paused").status_code == 200
    assert _is_staff(staff_member.user)


def test_nobody_bans_the_owner(
    organization: Organization, organization_owner_user: RevelUser, manager: RevelUser
) -> None:
    owner = OrganizationMember.objects.create(organization=organization, user=organization_owner_user)

    for actor in (manager, organization_owner_user):
        assert _put(actor, owner, "banned").status_code == 403
    owner.refresh_from_db()
    assert owner.status == Status.ACTIVE


def test_lifting_the_ban_does_not_give_the_staff_role_back(
    organization: Organization, organization_owner_user: RevelUser, staff_member: OrganizationMember
) -> None:
    for status in ("banned", "active"):
        set_member_status(organization_owner_user, organization, staff_member.user, status)

    assert not _is_staff(staff_member.user)


def test_a_banned_member_cannot_be_made_staff(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser
) -> None:
    OrganizationMember.objects.create(organization=organization, user=nonmember_user, status=Status.BANNED)

    response = call(
        client_for(organization_owner_user),
        "POST",
        "create_organization_staff",
        slug=organization.slug,
        user_id=nonmember_user.pk,
    )

    assert (response.status_code, response.json()["detail"]) == (400, "A blacklisted person cannot be made staff.")
    assert not _is_staff(nonmember_user)


def test_a_ban_locks_the_organization_before_the_member(
    organization_owner_user: RevelUser, staff_member: OrganizationMember
) -> None:
    with CaptureQueriesContext(connection) as queries:
        assert _put(organization_owner_user, staff_member, "banned").status_code == 200

    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]]
    tables = [sql.split(' FROM "')[1].split('"')[0] for sql in locks]
    assert tables.index("events_organization") < tables.index("events_membershipsubscription")
    assert tables.index("events_membershipsubscription") < tables.index("events_organizationmember")


def test_a_staff_link_claim_locks_the_organization_before_the_ban_check(
    organization: Organization, organization_owner_user: RevelUser, nonmember_user: RevelUser
) -> None:
    """The ban takes the same row lock, so a claim cannot add the staff role in the middle of a ban."""
    token = OrganizationToken.objects.create(
        organization=organization, issuer=organization_owner_user, grants_membership=False, grants_staff_status=True
    )

    with CaptureQueriesContext(connection) as queries:
        response = call(client_for(nonmember_user), "POST", "organization_claim_invitation", token=token.pk)

    assert response.status_code == 200, response.content
    statements = [q["sql"] for q in queries]
    # FOR UPDATE without OF locks every joined table.
    lock = next(i for i, sql in enumerate(statements) if 'JOIN "events_organization"' in sql and "FOR UPDATE" in sql)
    assert statements[lock].rstrip().endswith("FOR UPDATE")
    assert lock < next(i for i, sql in enumerate(statements) if 'FROM "events_blacklist"' in sql)


def test_a_ban_in_the_django_admin_removes_the_staff_role(
    superuser: RevelUser, staff_member: OrganizationMember, client: Client
) -> None:
    client.force_login(superuser)
    url = reverse("admin:events_organizationmember_change", args=[staff_member.pk])
    fields = {
        "user": str(staff_member.user_id),
        "organization": str(staff_member.organization_id),
        "tier": str(staff_member.tier_id or ""),
        "status": staff_member.status,
    }
    data = fields | {f"initial-{name}": value for name, value in fields.items()}

    with CaptureQueriesContext(connection) as queries:
        response = client.post(url, {**data, "status": "banned"})

    assert response.status_code == 302
    staff_member.refresh_from_db()
    assert staff_member.status == Status.BANNED
    assert not _is_staff(staff_member.user)
    assert any('"events_organization"' in q["sql"] and "FOR NO KEY UPDATE" in q["sql"] for q in queries)
