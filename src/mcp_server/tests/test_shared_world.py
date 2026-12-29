"""The protections of the shared world (see ``conftest.py``): only a test database, and no test that destroys it."""

import typing as t
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import connection
from django.test import TestCase

from mcp_server.tests import conftest


@pytest.mark.django_db
def test_a_database_test_does_not_run_on_the_configured_database() -> None:
    assert connection.settings_dict["NAME"] != conftest.CONFIGURED_DATABASE


def test_without_a_test_database_the_world_is_not_built(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run with only no-database tests has no test database: the fixture must not open the configured one."""
    monkeypatch.setitem(connection.settings_dict, "NAME", conftest.CONFIGURED_DATABASE)
    blocker = mock.Mock()
    fixture = t.cast(t.Any, conftest._shared_world).__wrapped__(None, blocker, "", mock.Mock())
    assert list(fixture) == [None]
    assert blocker.mock_calls == [], "the fixture asked for database access"


def _item(marker: pytest.MarkDecorator | None = None, **attrs: t.Any) -> t.Any:
    mark = marker.mark if marker else None
    return SimpleNamespace(
        **{"nodeid": "x", "cls": None, "fixturenames": [], "get_closest_marker": lambda name: mark, **attrs}
    )


@pytest.mark.parametrize(
    "item",
    [
        _item(pytest.mark.django_db(transaction=True)),
        _item(pytest.mark.django_db(True)),
        _item(pytest.mark.django_db(reset_sequences=True)),
        _item(fixturenames=["transactional_db"]),
        _item(cls=TestCase),
    ],
    ids=["transaction", "positional", "reset-sequences", "fixture", "django-testcase"],
)
def test_a_test_that_would_destroy_the_world_is_refused(item: t.Any) -> None:
    with pytest.raises(pytest.fail.Exception, match="share one world"):
        conftest.pytest_runtest_setup(item)


def test_a_normal_test_is_not_refused() -> None:
    conftest.pytest_runtest_setup(_item(pytest.mark.django_db))
    conftest.pytest_runtest_setup(_item())


@pytest.mark.django_db
def test_a_test_that_closes_the_connection_fails_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = t.cast(t.Any, conftest._world_survives).__wrapped__
    check = fixture(mock.Mock())
    next(check)
    monkeypatch.setattr(connection, "closed_in_transaction", True)
    with pytest.raises(pytest.fail.Exception, match="closed the database connection"):
        next(check)
    monkeypatch.undo()
    assert list(fixture(mock.Mock())) == [None]
