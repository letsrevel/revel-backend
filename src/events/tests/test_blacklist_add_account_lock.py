"""An add that links an account locks the account row first (lock order: RevelUser -> Organization -> Blacklist)."""

import typing as t
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.models import Blacklist, Organization
from events.service import blacklist_service

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def owner(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(username="lock_owner", email="lock_owner@example.com", password="x")


@pytest.fixture
def org(owner: RevelUser) -> Organization:
    return Organization.objects.create(name="Lock Org", slug="lock-org", owner=owner)


@pytest.fixture
def target(django_user_model: type[RevelUser]) -> RevelUser:
    return django_user_model.objects.create_user(
        username="lock_target", email="lock_target@example.com", password="x", email_verified=True
    )


@pytest.fixture
def closing_target(target: RevelUser) -> RevelUser:
    RevelUser.objects.filter(pk=target.pk).update(deletion_requested_at=timezone.now())
    target.refresh_from_db()
    return target


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


def _account_lock(sql: str) -> bool:
    return "FOR NO KEY UPDATE" in sql and '"accounts_reveluser"' in sql


def _org_lock(sql: str) -> bool:
    return "FOR NO KEY UPDATE" in sql and '"events_organization"' in sql


def _assert_account_locked_before_org(queries: list[dict[str, str]]) -> None:
    sql = [q["sql"] for q in queries]
    account = next(i for i, q in enumerate(sql) if _account_lock(q))
    org = next(i for i, q in enumerate(sql) if _org_lock(q))
    assert account < org


def test_quick_add_of_an_account_being_deleted_is_refused(
    org: Organization, owner: RevelUser, closing_target: RevelUser
) -> None:
    with pytest.raises(HttpError) as exc:
        blacklist_service.add_to_blacklist(org, owner, user=closing_target)

    assert exc.value.status_code == 400
    assert not Blacklist.objects.filter(organization=org).exists()


def test_manual_add_by_the_email_of_an_account_being_deleted_does_not_link(
    org: Organization, owner: RevelUser, closing_target: RevelUser
) -> None:
    entry = blacklist_service.add_to_blacklist(org, owner, email=closing_target.email)

    assert entry.user is None
    assert entry.email == closing_target.email


def test_manual_add_by_the_email_of_an_open_account_still_links(
    org: Organization, owner: RevelUser, target: RevelUser
) -> None:
    entry = blacklist_service.add_to_blacklist(org, owner, email=target.email)

    assert entry.user_id == target.pk


def test_admin_add_with_an_account_being_deleted_is_refused(
    org: Organization, closing_target: RevelUser, admin_client: Client
) -> None:
    response = admin_client.post(
        reverse("admin:events_blacklist_add"),
        {"organization": str(org.pk), "user": str(closing_target.pk), "reason": "x", "email": "someone@example.com"},
    )

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:events_blacklist_changelist")
    assert not Blacklist.objects.filter(organization=org).exists()
    assert any("being deleted" in str(m) for m in get_messages(response.wsgi_request))


def test_quick_add_locks_the_account_before_the_organization(
    org: Organization, owner: RevelUser, target: RevelUser
) -> None:
    with CaptureQueriesContext(connection) as ctx:
        blacklist_service.add_to_blacklist(org, owner, user=target)

    _assert_account_locked_before_org(ctx.captured_queries)


def test_admin_add_with_an_account_locks_the_account_before_the_organization(
    org: Organization, target: RevelUser, admin_client: Client
) -> None:
    with CaptureQueriesContext(connection) as ctx:
        response = admin_client.post(
            reverse("admin:events_blacklist_add"),
            {"organization": str(org.pk), "user": str(target.pk), "reason": "x", "email": target.email},
        )

    assert response.status_code == 302, response.content[:500]
    assert Blacklist.objects.filter(organization=org, user=target).exists()
    _assert_account_locked_before_org(ctx.captured_queries)


def test_manual_add_does_not_link_an_account_whose_email_changed_after_the_match(
    org: Organization, owner: RevelUser, target: RevelUser
) -> None:
    """The account was matched by email before the lock. A change that committed meanwhile must not be linked."""
    stale = RevelUser.objects.get(pk=target.pk)
    old_email = target.email
    RevelUser.objects.filter(pk=target.pk).update(email="changed@example.com")

    with patch.object(blacklist_service, "find_user_by_verified_email", return_value=stale):
        entry = blacklist_service.add_to_blacklist(org, owner, email=old_email)

    assert entry.user_id is None
    assert entry.email == old_email


def test_quick_add_stores_the_email_that_the_database_holds(
    org: Organization, owner: RevelUser, target: RevelUser
) -> None:
    """The caller passed an instance read before the lock. The entry uses the committed email."""
    stale = RevelUser.objects.get(pk=target.pk)
    RevelUser.objects.filter(pk=target.pk).update(email="changed@example.com")

    entry = blacklist_service.add_to_blacklist(org, owner, user=stale)

    assert entry.user_id == target.pk
    assert entry.email == "changed@example.com"
