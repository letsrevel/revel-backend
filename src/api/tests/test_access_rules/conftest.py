"""Fixtures of the access rule tests: the outside world is faked, and mail goes to its real address."""

import typing as t
from collections.abc import Iterator
from pathlib import Path

import pytest

from api.tests.helpers.http import send_mail_to_real_addresses
from api.tests.helpers.organizer import Organizer
from api.tests.helpers.outside import Outside, outside_world


@pytest.fixture(autouse=True)
def outside(settings: t.Any, tmp_path: Path) -> Iterator[Outside]:
    """Fake every outside service; any other connection fails the test."""
    with outside_world(settings, tmp_path) as world:
        yield world


@pytest.fixture
def organizer(db: None, outside: Outside) -> Organizer:
    """The owner of a public organization, who sets things up through the API."""
    send_mail_to_real_addresses()
    return Organizer()
