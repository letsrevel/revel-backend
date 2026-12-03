"""An account deletion locks the entries that the account created, and their organizations, first (#1653).

``Blacklist.created_by`` is set to NULL when the account is deleted. That write must find the rows and their
organizations already locked, in the global lock order. The tests use ``transaction=True`` and a second
connection on its own thread: a probe with ``NOWAIT`` shows which rows the first transaction holds.
"""

import threading
import typing as t

import pytest
from django.db import close_old_connections, connection, transaction
from django.db.utils import OperationalError

from accounts.models import RevelUser
from events.models import Blacklist, Organization
from events.service.blacklist_retention import _lock_entries_and_organizations


def _locked_by_other_transaction(sql: str, pk: t.Any) -> bool:
    """Whether ``SELECT ... NOWAIT`` on ``pk`` fails in a separate connection."""
    result: list[bool] = []

    def probe() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql, [pk])
            result.append(False)
        except OperationalError:
            result.append(True)
        finally:
            close_old_connections()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=10)
    assert result, "The probe did not finish"
    return result[0]


@pytest.mark.django_db(transaction=True)
def test_deletion_locks_created_entries_and_their_organizations(django_user_model: type[RevelUser]) -> None:
    """The entries created by the account, in an organization with no linked entry, are locked before any write."""
    owner = django_user_model.objects.create_user(username="o1653", email="o1653@example.com", password="x")
    leaving = django_user_model.objects.create_user(username="l1653", email="l1653@example.com", password="x")
    org_linked = Organization.objects.create(name="Linked 1653", slug="linked-1653", owner=owner)
    org_created = Organization.objects.create(name="Created 1653", slug="created-1653", owner=owner)
    linked = Blacklist.objects.create(organization=org_linked, user=leaving, email="a1653@example.com")
    created = Blacklist.objects.create(organization=org_created, created_by=leaving, email="b1653@example.com")

    with transaction.atomic():
        entries = _lock_entries_and_organizations(leaving)

        assert [e.pk for e in entries] == [linked.pk]
        row = "SELECT 1 FROM events_blacklist WHERE id = %s FOR UPDATE NOWAIT"
        org = "SELECT 1 FROM events_organization WHERE id = %s FOR NO KEY UPDATE NOWAIT"
        assert _locked_by_other_transaction(row, linked.pk)
        assert _locked_by_other_transaction(row, created.pk)
        assert _locked_by_other_transaction(org, org_linked.pk)
        assert _locked_by_other_transaction(org, org_created.pk)
