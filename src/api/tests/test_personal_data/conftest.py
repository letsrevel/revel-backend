"""Fixtures of the personal data tests: the outside world is faked, and stored files go to a folder of the test."""

import copy
import dataclasses
import time
import typing as t
from collections.abc import Iterator
from pathlib import Path

import pytest
from django.core.files.storage import default_storage
from django.db import transaction

from accounts.models import RevelUser
from api.tests.helpers.http import export_via_api
from api.tests.helpers.markers import Markers
from api.tests.helpers.outside import Outside, outside_world
from api.tests.test_personal_data.full_life import build_full_life


@pytest.fixture(autouse=True)
def outside(settings: t.Any, tmp_path: Path) -> Iterator[Outside]:
    """Fake every outside service; any other connection fails the test."""
    with outside_world(settings, tmp_path) as world:
        yield world


@dataclasses.dataclass
class Snapshot:
    """The export of the full-life person, frozen: no database objects."""

    data: dict[str, t.Any]
    raw: str
    markers: Markers
    ids: dict[str, str]
    organizations: dict[str, tuple[str, str, str]]
    files: dict[str, str]
    exported_at: float


_snapshots: list[Snapshot] = []


def _stored_files(user: RevelUser) -> dict[str, str]:
    """The storage names of the files that the export links to; each one is in the storage."""
    upload = user.questionnaire_files.get()
    files = {name: str(getattr(upload, name).name) for name in ("file", "thumbnail", "preview")}
    files["invoice"] = str(user.attendee_invoices.get().pdf_file.name)
    assert [name for name in files.values() if not default_storage.exists(name)] == []
    return files


def _build_snapshot() -> Snapshot:
    """Build the person and export in a savepoint that is rolled back."""
    with transaction.atomic():
        full_life = build_full_life()
        data, raw = export_via_api(full_life.user)
        organizations = {key: (str(o.pk), o.name, o.slug) for key, o in full_life.organizations.items()}
        ids = {**full_life.ids, "main_event": str(full_life.main_event.pk), "rsvp_event": str(full_life.rsvp_event.pk)}
        files = _stored_files(full_life.user)
        transaction.set_rollback(True)
    return Snapshot(
        data=data,
        raw=raw,
        markers=full_life.markers,
        ids=ids,
        organizations=organizations,
        files=files,
        exported_at=time.time(),
    )


@pytest.fixture
def full_export(db: None, outside: Outside) -> Snapshot:
    """The export of the full-life person; built once in each process."""
    if not _snapshots:
        _snapshots.append(_build_snapshot())
    return dataclasses.replace(_snapshots[0], data=copy.deepcopy(_snapshots[0].data))
