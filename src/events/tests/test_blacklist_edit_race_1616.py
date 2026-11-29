"""A blacklist entry edit never overwrites a concurrent account deletion or hides a deleted row (#1616).

The tests that need a committed concurrent change use ``transaction=True``. A change made inside the request's
own transaction is rolled back with it, and then the assertions cannot fail. The threaded test uses two real
connections.
"""

import threading
import typing as t
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import close_old_connections, connection, transaction
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ninja.errors import HttpError

from accounts.models import RevelUser
from events.admin.blacklist import BlacklistAdmin
from events.models import Blacklist, Organization
from events.service import blacklist_service
from events.service.blacklist_retention import detach_blacklist_entries_of_account
from events.tests.test_cancel_race_1431_1450 import _assert_waits_on_lock, _Pause, _Runner

EMAIL = "race1616@example.com"


@pytest.fixture(autouse=True)
def plain_static_storage(settings: t.Any) -> None:
    """Admin pages render static URLs; the hashed manifest storage has no manifest in tests."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def admin_client(superuser: RevelUser) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


@pytest.fixture
def entry(organization: Organization) -> Blacklist:
    return Blacklist.objects.create(
        organization=organization,
        email=EMAIL,
        telegram_username="race_handle",
        first_name="Ada",
        last_name="Lovelace",
        reason="old",
    )


def _run_in_other_connection(fn: t.Callable[[], t.Any]) -> None:
    """Run ``fn`` on its own thread, so on its own connection and its own committed transaction."""

    def target() -> None:
        try:
            fn()
        finally:
            close_old_connections()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=20)
    assert not thread.is_alive()


def _org_lock(sql: str) -> bool:
    return "FOR NO KEY UPDATE" in sql and '"events_organization"' in sql


# --- Admin: only the reason is editable on an existing entry -----------------------------------------------------


@pytest.mark.django_db
class TestAdminChange:
    def test_only_reason_is_editable_on_change(self, entry: Blacklist, admin_client: Client) -> None:
        response = admin_client.get(reverse("admin:events_blacklist_change", args=[entry.pk]))

        assert response.status_code == 200
        assert list(response.context["adminform"].form.fields) == ["reason"]

    def test_every_field_is_editable_on_add(self, admin_client: Client) -> None:
        response = admin_client.get(reverse("admin:events_blacklist_add"))

        assert {"organization", "email", "telegram_username", "first_name", "reason"} <= set(
            response.context["adminform"].form.fields
        )

    def test_a_change_post_writes_only_the_reason(self, entry: Blacklist, admin_client: Client) -> None:
        data = {"reason": "new", "telegram_username": "hacked", "first_name": "Zed", "email": "other@example.com"}

        response = admin_client.post(reverse("admin:events_blacklist_change", args=[entry.pk]), data)

        assert response.status_code == 302, response.content[:500]
        entry.refresh_from_db()
        assert entry.reason == "new"
        assert (entry.telegram_username, entry.first_name, entry.email) == ("race_handle", "Ada", EMAIL)

    def test_a_change_locks_the_organization_before_the_row(self, entry: Blacklist, admin_client: Client) -> None:
        with CaptureQueriesContext(connection) as ctx:
            admin_client.post(reverse("admin:events_blacklist_change", args=[entry.pk]), {"reason": "new"})

        sql = [q["sql"] for q in ctx.captured_queries]
        org = next(i for i, q in enumerate(sql) if _org_lock(q))
        row = next(i for i, q in enumerate(sql) if "FOR UPDATE" in q and '"events_blacklist"' in q)
        assert org < row

    def test_a_delete_locks_the_organization_before_the_delete(self, entry: Blacklist, admin_client: Client) -> None:
        with CaptureQueriesContext(connection) as ctx:
            response = admin_client.post(reverse("admin:events_blacklist_delete", args=[entry.pk]), {"post": "yes"})

        assert response.status_code == 302
        assert not Blacklist.objects.filter(pk=entry.pk).exists()
        sql = [q["sql"] for q in ctx.captured_queries]
        org = next(i for i, q in enumerate(sql) if _org_lock(q))
        delete = next(i for i, q in enumerate(sql) if q.startswith('DELETE FROM "events_blacklist"'))
        assert org < delete

    def test_a_bulk_delete_locks_the_organizations_in_pk_order_before_the_delete(
        self, admin_client: Client, superuser: RevelUser, organization: Organization
    ) -> None:
        # Heap order is creation order. Create organizations until the newest has the lower pk, so that a lock
        # loop without ``order_by("pk")`` would lock them in the wrong order.
        high = organization
        for i in range(100):
            low = Organization.objects.create(name=f"Bulk Org {i}", slug=f"bulk-org-{i}", owner=superuser)
            if low.pk < high.pk:
                break
            high = low
        assert low.pk < high.pk
        first = Blacklist.objects.create(organization=high, email="bulk1@example.com")
        second = Blacklist.objects.create(organization=low, email="bulk2@example.com")

        with CaptureQueriesContext(connection) as ctx:
            response = admin_client.post(
                reverse("admin:events_blacklist_changelist"),
                {"action": "delete_selected", "_selected_action": [first.pk, second.pk], "post": "yes"},
            )

        assert response.status_code == 302, response.content[:500]
        assert not Blacklist.objects.filter(pk__in=[first.pk, second.pk]).exists()
        sql = [q["sql"] for q in ctx.captured_queries]
        locks = [i for i, q in enumerate(sql) if _org_lock(q)]
        delete = next(i for i, q in enumerate(sql) if q.startswith('DELETE FROM "events_blacklist"'))
        assert len(locks) == 2
        assert max(locks) < delete
        locked_pks = [pk for i in locks for pk in (low.pk, high.pk) if pk.hex in sql[i].replace("-", "")]
        assert locked_pks == [low.pk, high.pk]


@pytest.mark.django_db(transaction=True)
def test_admin_change_of_an_entry_deleted_meanwhile_redirects_with_a_message(
    entry: Blacklist, admin_client: Client
) -> None:
    """The deletion commits on its own connection between the form load and the save.

    The old full save inserted the row again (or failed on a deleted FK). It must show a message and redirect.
    """
    original = BlacklistAdmin.save_model

    def delete_then_save(self: BlacklistAdmin, request: t.Any, obj: Blacklist, form: t.Any, change: bool) -> None:
        _run_in_other_connection(lambda: Blacklist.objects.filter(pk=obj.pk).delete())
        original(self, request, obj, form, change)

    with patch.object(BlacklistAdmin, "save_model", delete_then_save):
        response = admin_client.post(reverse("admin:events_blacklist_change", args=[entry.pk]), {"reason": "new"})

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:events_blacklist_changelist")
    assert not Blacklist.objects.filter(pk=entry.pk).exists()
    assert any("no longer exists" in str(m) for m in get_messages(response.wsgi_request))


@pytest.mark.django_db(transaction=True)
def test_admin_delete_of_an_entry_deleted_meanwhile_does_not_fail(entry: Blacklist, admin_client: Client) -> None:
    """The row is gone when ``delete_model`` runs. The delete must still lock the organization and not raise.

    The admin writes its log entry before ``delete_model``, so the log entry says nothing about this case.
    """
    original = BlacklistAdmin.delete_model

    def delete_then_delete(self: BlacklistAdmin, request: t.Any, obj: Blacklist) -> None:
        _run_in_other_connection(lambda: Blacklist.objects.filter(pk=obj.pk).delete())
        original(self, request, obj)

    with (
        patch.object(BlacklistAdmin, "delete_model", delete_then_delete),
        CaptureQueriesContext(connection) as ctx,
    ):
        response = admin_client.post(reverse("admin:events_blacklist_delete", args=[entry.pk]), {"post": "yes"})

    assert response.status_code == 302
    assert any(_org_lock(q["sql"]) for q in ctx.captured_queries)


# --- Service / API ------------------------------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestServiceStaleEntry:
    """Each call gets an entry object loaded before the row was deleted and committed."""

    def test_update_of_a_deleted_entry_is_a_404(self, entry: Blacklist) -> None:
        stale = Blacklist.objects.get(pk=entry.pk)
        Blacklist.objects.filter(pk=entry.pk).delete()

        with pytest.raises(HttpError) as err:
            blacklist_service.update_blacklist_entry(stale, reason="new")

        assert err.value.status_code == 404

    def test_remove_of_a_deleted_entry_is_a_404(self, entry: Blacklist) -> None:
        stale = Blacklist.objects.get(pk=entry.pk)
        Blacklist.objects.filter(pk=entry.pk).delete()

        with pytest.raises(HttpError) as err:
            blacklist_service.remove_from_blacklist(stale)

        assert err.value.status_code == 404

    def test_update_writes_to_the_locked_row_not_the_stale_one(self, entry: Blacklist) -> None:
        stale = Blacklist.objects.get(pk=entry.pk)
        assert stale.first_name == "Ada"
        Blacklist.objects.filter(pk=entry.pk).update(first_name=None, last_name=None)

        returned = blacklist_service.update_blacklist_entry(stale, reason="new")

        # The returned object comes from the locked row, so it carries the database value, not the stale one.
        assert (returned.reason, returned.first_name, returned.last_name) == ("new", None, None)
        entry.refresh_from_db()
        assert (entry.reason, entry.first_name, entry.last_name) == ("new", None, None)


@pytest.mark.django_db
class TestServiceTakesTheOrganizationLock:
    def test_update_locks_the_organization(self, entry: Blacklist) -> None:
        with patch.object(
            blacklist_service,
            "lock_organization_for_staff_changes",
            wraps=blacklist_service.lock_organization_for_staff_changes,
        ) as lock:
            blacklist_service.update_blacklist_entry(entry, reason="new")

        lock.assert_called_once()

    def test_remove_locks_the_organization(self, entry: Blacklist) -> None:
        with patch.object(
            blacklist_service,
            "lock_organization_for_staff_changes",
            wraps=blacklist_service.lock_organization_for_staff_changes,
        ) as lock:
            blacklist_service.remove_from_blacklist(entry)

        lock.assert_called_once()
        assert not Blacklist.objects.filter(pk=entry.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_an_edit_and_an_account_deletion_on_one_entry_do_not_lose_an_identifier(
    organization: Organization, django_user_model: type[RevelUser]
) -> None:
    """The deletion retention holds the organization lock; the API edit must wait for it, then apply on the result.

    Without the organization lock in ``update_blacklist_entry`` the edit does not wait and runs beside the
    deletion on a stale entry.
    """
    account = django_user_model.objects.create_user(username="race_acc", email=EMAIL, password="pass")
    linked = Blacklist.objects.create(
        organization=organization, user=account, email=EMAIL, first_name="Ada", reason="old"
    )
    stale = Blacklist.objects.get(pk=linked.pk)

    def delete_account_blacklist() -> None:
        with transaction.atomic():
            detach_blacklist_entries_of_account(account)

    runner = _Runner()
    pause = _Pause(_org_lock)
    runner.start("deletion", delete_account_blacklist, pause)
    assert pause.reached.wait(timeout=10), "the deletion never took the organization lock"
    edit = runner.start("edit", lambda: blacklist_service.update_blacklist_entry(stale, reason="edited"))
    try:
        _assert_waits_on_lock(edit)
    finally:
        pause.release.set()
        runner.join()

    assert runner.outcome["deletion"][0] == "ok", runner.outcome["deletion"]
    assert runner.outcome["edit"][0] == "ok", runner.outcome["edit"]
    kept = Blacklist.objects.get(organization=organization)
    assert kept.user_id is None
    assert kept.email == EMAIL
    assert kept.first_name is None
    assert kept.reason == "edited"
