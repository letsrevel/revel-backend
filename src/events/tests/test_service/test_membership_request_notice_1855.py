"""Staff get the request notice when a blacklist removal or an admin whitelist edit frees a waiting application (#1855).

``transaction=True``: the notice goes through ``transaction.on_commit``, which pytest-django would
otherwise roll back unrun.
"""

import typing as t
from unittest import mock

import pytest
from django.test.client import Client
from django.urls import reverse

from accounts.models import RevelUser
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

    # A second save without a status change schedules nothing.
    with mock.patch("events.service.membership_manager.advance_pending_applications") as advance:
        response = admin_client.post(url, _whitelist_form(whitelist_request, WhitelistRequest.Status.APPROVED, entries))
    assert response.status_code == 302
    advance.assert_not_called()
    assert _request_notices(sent) == 1


def test_blacklist_removal_keeps_advancing_after_a_refused_row(
    org: Organization,
    nonmember_user: RevelUser,
    organization_owner_user: RevelUser,
    sent: list[NotificationType],
) -> None:
    """A row the free completion refuses does not stop the sweep: the next applicant is still advanced."""
    application, (entry,) = _blocked_application(org, nonmember_user, organization_owner_user)
    other = OrganizationMembershipRequest.objects.create(
        organization=org, user=organization_owner_user, tier=application.tier
    )
    refused_pk: list[t.Any] = []

    def refuse_first(row: OrganizationMembershipRequest) -> t.Any:
        if not refused_pk:
            refused_pk.append(row.pk)
            raise MembershipApplicationIneligibleError("refused", mock.Mock())
        return advance_application(row)

    with mock.patch("events.service.membership_manager.advance_application", side_effect=refuse_first) as spy:
        blacklist_service.remove_from_blacklist(entry)

    assert spy.call_count == 2
    assert {call.args[0].pk for call in spy.call_args_list} == {application.pk, other.pk}
