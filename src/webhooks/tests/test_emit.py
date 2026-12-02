"""Tests for emit()."""

import typing as t
from collections.abc import Callable
from contextlib import AbstractContextManager
from unittest.mock import MagicMock

import pydantic
import pytest
from django.db import transaction

from events.models import Organization
from events.suppression import suppress_outbound_events
from webhooks import catalog, tasks
from webhooks.catalog import EventSpec, TestPingPayload, register
from webhooks.models import Destination, OutboundEvent
from webhooks.service.emit import emit

pytestmark = pytest.mark.django_db

CaptureOnCommit = Callable[..., AbstractContextManager[list[t.Any]]]


@pytest.fixture
def delay(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the fan_out task's delay with a mock."""
    mock = MagicMock()
    monkeypatch.setattr(tasks.fan_out, "delay", mock)
    return mock


def test_emit_dispatches_on_commit_with_str_id(
    delay: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """The row exists at once. The dispatch happens on commit, with the id as a string."""
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        event = emit("test.ping", None, {"message": "hi"}, "k1")
    assert event is not None
    assert event.payload == {"message": "hi"}
    delay.assert_not_called()
    for callback in callbacks:
        callback()
    delay.assert_called_once_with(str(event.id))


def test_emit_accepts_model_instance(delay: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit) -> None:
    """A payload model of the right class is accepted and dumped to JSON."""
    with django_capture_on_commit_callbacks(execute=True):
        event = emit("test.ping", None, TestPingPayload(), "k2")
    assert event is not None
    assert event.payload == {"message": "Test notification from Revel"}


def test_emit_duplicate_key_returns_none(delay: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit) -> None:
    """The same dedup key twice gives one row and one dispatch."""
    with django_capture_on_commit_callbacks(execute=True):
        first = emit("test.ping", None, {}, "dup")
        second = emit("test.ping", None, {}, "dup")
    assert first is not None
    assert second is None
    assert OutboundEvent.objects.filter(dedup_key="dup").count() == 1
    assert delay.call_count == 1


@pytest.mark.django_db(transaction=True)
def test_emit_rolled_back_leaves_nothing(delay: MagicMock) -> None:
    """A rollback removes the row and the dispatch never runs."""

    class _Boom(Exception):
        pass

    with pytest.raises(_Boom), transaction.atomic():
        emit("test.ping", None, {}, "rb")
        raise _Boom
    assert not OutboundEvent.objects.filter(dedup_key="rb").exists()
    delay.assert_not_called()


def test_emit_duplicate_inside_atomic_keeps_transaction_usable(delay: MagicMock) -> None:
    """A conflict does not break the surrounding transaction."""
    emit("test.ping", None, {}, "dup2")
    with transaction.atomic():
        assert emit("test.ping", None, {}, "dup2") is None
        assert OutboundEvent.objects.count() == 1


def test_emit_suppressed_writes_nothing(delay: MagicMock, django_capture_on_commit_callbacks: CaptureOnCommit) -> None:
    """A suppressed emit returns None and writes nothing."""
    with django_capture_on_commit_callbacks(execute=True), suppress_outbound_events():
        assert emit("test.ping", None, {}, "sup") is None
    assert not OutboundEvent.objects.exists()
    delay.assert_not_called()


def test_emit_dedup_key_length_limit(delay: MagicMock) -> None:
    """A key over the column limit raises before any write. A key at the limit works."""
    with pytest.raises(ValueError, match="dedup_key is longer than 200 characters"):
        emit("test.ping", None, {}, "k" * 201)
    assert not OutboundEvent.objects.exists()

    assert emit("test.ping", None, {}, "k" * 200) is not None


def test_emit_invalid_payload_raises(delay: MagicMock) -> None:
    """A payload that fails the schema raises and writes nothing."""
    with pytest.raises(pydantic.ValidationError):
        emit("test.ping", None, {"message": 5}, "bad")
    assert not OutboundEvent.objects.exists()


def test_emit_wrong_model_class_raises(delay: MagicMock) -> None:
    """A payload model of another class raises TypeError."""

    class Other(pydantic.BaseModel):
        message: str = "x"

    with pytest.raises(TypeError):
        emit("test.ping", None, Other(), "wrong")
    assert not OutboundEvent.objects.exists()


def test_emit_unknown_type_raises(delay: MagicMock) -> None:
    """An unknown type raises ValueError."""
    with pytest.raises(ValueError, match="unknown webhook event type"):
        emit("nope.nope", None, {}, "u")


def test_emit_organization_required_without_operator_scope(delay: MagicMock, organization: Organization) -> None:
    """An organization-only type needs an organization."""
    register(
        EventSpec(
            type="test.org_only",
            scopes=frozenset({Destination.Scope.ORGANIZATION}),
            payload_schema=TestPingPayload,
        )
    )
    try:
        with pytest.raises(ValueError, match="organization is required"):
            emit("test.org_only", None, {}, "o1")
        assert emit("test.org_only", organization, {}, "o2") is not None
    finally:
        del catalog.CATALOG["test.org_only"]


def test_emit_dispatch_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: CaptureOnCommit
) -> None:
    """A broker failure on dispatch is logged, not raised."""
    monkeypatch.setattr(tasks.fan_out, "delay", MagicMock(side_effect=RuntimeError("broker down")))
    with django_capture_on_commit_callbacks(execute=True):
        event = emit("test.ping", None, {}, "broker")
    assert event is not None
    assert OutboundEvent.objects.filter(dedup_key="broker").exists()
