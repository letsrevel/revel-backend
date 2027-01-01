"""Staff get the request notice when a blacklist removal or an admin whitelist edit frees a waiting application (#1855).

``transaction=True``: the notice goes through ``transaction.on_commit``, which pytest-django would
otherwise roll back unrun.
"""

import typing as t
from unittest import mock

import pytest
from django.contrib.admin import site as admin_site
from django.db import transaction
from django.http import Http404
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
from events.admin.blacklist import BlacklistAdmin
from events.models import (
    Blacklist,
    MembershipTier,
    Organization,
    OrganizationMembershipRequest,
    WhitelistRequest,
)
from events.service import blacklist_service
from events.service.membership_manager import (
    MembershipApplicationIneligibleError,
    advance_application,
    advance_pending_applications,
    apply_for_membership,
)
from notifications.enums import NotificationType
from notifications.signals import notification_requested

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def sent() -> t.Iterator[list[NotificationType]]:
    calls: list[NotificationType] = []
    with mock.patch.object(
        notification_requested, "send", side_effect=lambda *a, **kw: calls.append(kw["notification_type"])
    ):
        yield calls


@pytest.fixture
def org(organization: Organization, organization_owner_user: RevelUser) -> Organization:
    organization.visibility = Organization.Visibility.PUBLIC
    organization.accept_membership_requests = True
    organization.save()
    return organization


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


def _request_notices(sent: list[NotificationType]) -> int:
    return sent.count(NotificationType.MEMBERSHIP_REQUEST_CREATED)


def _blocked_application(
    org: Organization, user: RevelUser, owner: RevelUser, *, entries: int = 1
) -> tuple[OrganizationMembershipRequest, list[Blacklist]]:
    """An application on an approval tier that waits because a fuzzy name entry matches the applicant."""
    user.first_name, user.last_name = "John", "Doe"
    user.save()
    rows = [
        Blacklist.objects.create(organization=org, first_name="John", last_name="Doe", created_by=owner)
        for _ in range(entries)
    ]
    tier = MembershipTier.objects.create(organization=org, name="Gated", requires_membership_approval=True)
    application, _ = apply_for_membership(
        user=user, organization=org, tier=tier, notes=None, questionnaire_submission_id=None
    )
    assert application.status == OrganizationMembershipRequest.Status.PENDING
    assert application.staff_notified_at is None
    return application, rows


def test_blacklist_removal_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    assert _request_notices(sent) == 0

    blacklist_service.remove_from_blacklist(entry)

    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None
    advance_application(application)
    assert _request_notices(sent) == 1


def test_blacklist_removal_keeps_an_applicant_still_blocked_by_another_entry_waiting(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    application, (first, _second) = _blocked_application(org, nonmember_user, organization_owner_user, entries=2)

    blacklist_service.remove_from_blacklist(first)

    assert _request_notices(sent) == 0
    application.refresh_from_db()
    assert application.staff_notified_at is None


def test_admin_delete_of_a_blacklist_entry_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    admin_client: Client,
    sent: list[NotificationType],
) -> None:
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)

    response = admin_client.post(reverse("admin:events_blacklist_delete", args=[entry.pk]), {"post": "yes"})

    assert response.status_code == 302, response.content[:500]
    assert not Blacklist.objects.filter(pk=entry.pk).exists()
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def test_admin_bulk_delete_of_blacklist_entries_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    admin_client: Client,
    sent: list[NotificationType],
) -> None:
    application, entries = _blocked_application(org, nonmember_user, organization_owner_user, entries=2)

    response = admin_client.post(
        reverse("admin:events_blacklist_changelist"),
        {"action": "delete_selected", "_selected_action": [str(e.pk) for e in entries], "post": "yes"},
    )

    assert response.status_code == 302, response.content[:500]
    assert not Blacklist.objects.filter(organization=org).exists()
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def _whitelist_form(whitelist_request: WhitelistRequest, status: str, entries: list[Blacklist]) -> dict[str, t.Any]:
    return {
        "organization": str(whitelist_request.organization_id),
        "user": str(whitelist_request.user_id),
        "message": whitelist_request.message,
        "status": status,
        "decided_by": "",
        "matched_blacklist_entries": [str(e.pk) for e in entries],
        # The hidden values of the change page: the row as stored (#2150).
        "initial-organization": str(whitelist_request.organization_id),
        "initial-user": str(whitelist_request.user_id),
        "initial-message": whitelist_request.message,
        "initial-status": whitelist_request.status,
        "initial-decided_by": "",
        "initial-matched_blacklist_entries": [str(e.pk) for e in entries],
    }


def test_admin_whitelist_status_edit_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    admin_client: Client,
    sent: list[NotificationType],
) -> None:
    application, entries = _blocked_application(org, nonmember_user, organization_owner_user)
    whitelist_request = WhitelistRequest.objects.create(organization=org, user=nonmember_user, message="me")
    whitelist_request.matched_blacklist_entries.set(entries)
    url = reverse("admin:events_whitelistrequest_change", args=[whitelist_request.pk])

    response = admin_client.post(url, _whitelist_form(whitelist_request, WhitelistRequest.Status.APPROVED, entries))

    assert response.status_code == 302, response.content[:2000]
    whitelist_request.refresh_from_db()
    assert whitelist_request.status == WhitelistRequest.Status.APPROVED
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None

    # A second save advances again, but the marker keeps it to one notice.
    response = admin_client.post(url, _whitelist_form(whitelist_request, WhitelistRequest.Status.APPROVED, entries))
    assert response.status_code == 302
    assert _request_notices(sent) == 1


def test_admin_whitelist_add_already_approved_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    admin_client: Client,
    sent: list[NotificationType],
) -> None:
    """An admin add of an approved request frees an applicant who had no request yet."""
    application, entries = _blocked_application(org, nonmember_user, organization_owner_user)
    draft = WhitelistRequest(organization=org, user=nonmember_user, message="me")

    response = admin_client.post(
        reverse("admin:events_whitelistrequest_add"), _whitelist_form(draft, WhitelistRequest.Status.APPROVED, entries)
    )

    assert response.status_code == 302, response.content[:2000]
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def test_blacklist_name_edit_that_ends_the_match_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)

    blacklist_service.update_blacklist_entry(entry, reason="typo fixed")
    assert _request_notices(sent) == 0  # a reason edit frees nobody and advances nothing

    blacklist_service.update_blacklist_entry(entry, first_name="Zygmunt", last_name="Quarterhouse")

    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def _advanced_pairs(spy: mock.MagicMock) -> set[tuple[t.Any, t.Any]]:
    return {(call.args[0].pk, call.args[1].pk) for call in spy.call_args_list}


def test_blacklist_removal_leaves_other_organizations_untouched(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """Only the matched applicant is advanced, and only in the entry's organization."""
    _blocked_application(org, nonmember_user, organization_owner_user)
    entry = Blacklist.objects.get(organization=org)
    other_org = Organization.objects.create(
        name="Other", slug="other-1855", owner=organization_owner_user, accept_membership_requests=True
    )
    other_tier = MembershipTier.objects.create(organization=other_org, name="Gated", requires_membership_approval=True)
    elsewhere = OrganizationMembershipRequest.objects.create(
        organization=other_org, user=nonmember_user, tier=other_tier
    )

    with mock.patch(
        "events.service.membership_manager.advance_pending_applications", wraps=advance_pending_applications
    ) as spy:
        blacklist_service.remove_from_blacklist(entry)

    assert _advanced_pairs(spy) == {(nonmember_user.pk, org.pk)}
    elsewhere.refresh_from_db()
    assert elsewhere.staff_notified_at is None


def test_blacklist_removal_does_not_advance_unrelated_applicants(
    org: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """An applicant the removed entry never matched keeps waiting, with no notice."""
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    public_user.first_name, public_user.last_name = "Alice", "Smith"
    public_user.save()
    unrelated = OrganizationMembershipRequest.objects.create(organization=org, user=public_user, tier=application.tier)

    with mock.patch(
        "events.service.membership_manager.advance_pending_applications", wraps=advance_pending_applications
    ) as spy:
        blacklist_service.remove_from_blacklist(entry)

    assert _advanced_pairs(spy) == {(nonmember_user.pk, org.pk)}
    unrelated.refresh_from_db()
    assert unrelated.staff_notified_at is None
    assert _request_notices(sent) == 1


def test_blacklist_removal_keeps_advancing_after_a_failing_applicant(
    org: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """One applicant whose advance raises does not cost the other matched applicant the notice."""
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    public_user.first_name, public_user.last_name = "John", "Doe"
    public_user.save()
    second = OrganizationMembershipRequest.objects.create(organization=org, user=public_user, tier=application.tier)
    calls = 0

    def fail_first(user: RevelUser, organization: Organization) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise Http404("gone")
        return advance_pending_applications(user, organization)

    with mock.patch("events.service.membership_manager.advance_pending_applications", side_effect=fail_first) as spy:
        blacklist_service.remove_from_blacklist(entry)

    assert spy.call_count == 2
    assert _advanced_pairs(spy) == {(nonmember_user.pk, org.pk), (public_user.pk, org.pk)}
    advanced = OrganizationMembershipRequest.objects.filter(
        pk__in=[application.pk, second.pk], staff_notified_at__isnull=False
    )
    assert advanced.count() == 1


def test_removing_a_hard_identifier_entry_notifies_staff_once(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """An email entry blocks by a hard identifier, not by name: its removal advances that applicant too."""
    entry = Blacklist.objects.create(organization=org, email=nonmember_user.email, created_by=organization_owner_user)
    tier = MembershipTier.objects.create(organization=org, name="Gated", requires_membership_approval=True)
    application = OrganizationMembershipRequest.objects.create(organization=org, user=nonmember_user, tier=tier)
    advance_application(application)  # still held: the gate answers BLACKLISTED, a non-terminal reason
    application.refresh_from_db()
    assert application.status == OrganizationMembershipRequest.Status.PENDING
    assert _request_notices(sent) == 0

    with mock.patch(
        "events.service.membership_manager.advance_pending_applications", wraps=advance_pending_applications
    ) as spy:
        blacklist_service.remove_from_blacklist(entry)

    assert _advanced_pairs(spy) == {(nonmember_user.pk, org.pk)}
    assert _request_notices(sent) == 1
    application.refresh_from_db()
    assert application.staff_notified_at is not None


def test_a_refused_row_does_not_stop_the_applicants_other_rows(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """A refusal on one of the user's rows is expected: the next row still advances and gets its notice."""
    first, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    other_tier = MembershipTier.objects.create(organization=org, name="Gated 2", requires_membership_approval=True)
    second = OrganizationMembershipRequest.objects.create(organization=org, user=nonmember_user, tier=other_tier)
    seen: list[t.Any] = []

    def refuse_first(row: OrganizationMembershipRequest) -> t.Any:
        seen.append(row.pk)
        if len(seen) == 1:
            raise MembershipApplicationIneligibleError("refused", mock.Mock())
        return advance_application(row)

    with mock.patch("events.service.membership_manager.service.advance_application", side_effect=refuse_first):
        blacklist_service.remove_from_blacklist(entry)

    assert set(seen) == {first.pk, second.pk}
    assert _request_notices(sent) == 1


def test_admin_delete_matches_the_entry_as_it_is_under_the_lock(
    org: Organization,
    nonmember_user: RevelUser,
    public_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """A rename that committed after the admin loaded the entry is matched, not the names from before it."""
    _, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    stale = Blacklist.objects.get(pk=entry.pk)  # what the admin delete page loaded
    public_user.first_name, public_user.last_name = "Alice", "Smith"
    public_user.save()
    tier = MembershipTier.objects.get(organization=org, name="Gated")
    renamed_holds = OrganizationMembershipRequest.objects.create(organization=org, user=public_user, tier=tier)
    Blacklist.objects.filter(pk=entry.pk).update(first_name="Alice", last_name="Smith")  # the concurrent rename
    sent.clear()

    with transaction.atomic():
        BlacklistAdmin(Blacklist, admin_site).delete_model(mock.Mock(), stale)

    renamed_holds.refresh_from_db()
    assert renamed_holds.staff_notified_at is not None


def test_a_deleted_row_does_not_stop_the_applicants_other_rows(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """A row deleted after the pks were read (the Django admin can delete a request) is skipped."""
    first, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    other_tier = MembershipTier.objects.create(organization=org, name="Gated 2", requires_membership_approval=True)
    second = OrganizationMembershipRequest.objects.create(organization=org, user=nonmember_user, tier=other_tier)
    seen: list[t.Any] = []

    def delete_first(row: OrganizationMembershipRequest) -> t.Any:
        seen.append(row.pk)
        if len(seen) == 1:
            OrganizationMembershipRequest.objects.filter(pk=row.pk).delete()
        return advance_application(row)

    with mock.patch("events.service.membership_manager.service.advance_application", side_effect=delete_first):
        blacklist_service.remove_from_blacklist(entry)

    assert set(seen) == {first.pk, second.pk}
    assert _request_notices(sent) == 1
