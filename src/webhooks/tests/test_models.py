"""Tests for the webhooks models, the suppression context variable and the log levels."""

import logging
import typing as t

import pytest
from django.db import IntegrityError, transaction

from events.models import Organization
from events.suppression import is_outbound_events_suppressed, suppress_outbound_events
from webhooks.models import Destination, OutboundEvent

pytestmark = pytest.mark.django_db

SECRET = "super-secret-token-123"


def _destination(scope: str, organization: Organization | None, **kwargs: t.Any) -> Destination:
    """Build an unsaved destination."""
    dest = Destination(
        scope=scope,
        organization=organization,
        provider=Destination.Provider.DISCORD,
        name="Ops channel",
        target_hint="#ops",
        **kwargs,
    )
    dest.set_credentials({"url": f"https://discord.com/api/webhooks/1/{SECRET}"})
    return dest


def test_check_constraint_rejects_operator_with_organization(organization: Organization) -> None:
    """An operator destination with an organization is rejected by the database."""
    with pytest.raises(IntegrityError), transaction.atomic():
        Destination.objects.bulk_create([_destination(Destination.Scope.OPERATOR, organization)])


def test_check_constraint_rejects_organization_scope_without_organization() -> None:
    """An organization destination without an organization is rejected by the database."""
    with pytest.raises(IntegrityError), transaction.atomic():
        Destination.objects.bulk_create([_destination(Destination.Scope.ORGANIZATION, None)])


def test_check_constraint_accepts_valid_rows(organization: Organization) -> None:
    """Both valid scope and organization combinations are saved."""
    _destination(Destination.Scope.OPERATOR, None).save()
    _destination(Destination.Scope.ORGANIZATION, organization).save()
    assert Destination.objects.count() == 2


def test_credentials_round_trip_and_str_has_no_secret(organization: Organization) -> None:
    """Credentials survive a save and a reload, and __str__ never shows them."""
    dest = _destination(Destination.Scope.ORGANIZATION, organization)
    dest.save()
    dest.refresh_from_db()
    assert dest.get_credentials() == {"url": f"https://discord.com/api/webhooks/1/{SECRET}"}
    assert str(dest) == "Ops channel (#ops)"
    assert SECRET not in str(dest)


def test_history_rows_have_no_credentials(organization: Organization) -> None:
    """The history table has no credentials column, so a secret never reaches it."""
    dest = _destination(Destination.Scope.ORGANIZATION, organization)
    dest.save()
    dest.name = "Renamed"
    dest.save()
    history_model = Destination.history.model
    assert "credentials" not in {f.name for f in history_model._meta.get_fields()}
    rows = list(Destination.history.filter(id=dest.id))
    assert len(rows) == 2
    assert all(not hasattr(row, "credentials") for row in rows)


def test_dedup_key_is_unique() -> None:
    """A second event with the same dedup_key is rejected."""
    OutboundEvent.objects.create(type="test.ping", payload={}, dedup_key="k1")
    with pytest.raises(IntegrityError), transaction.atomic():
        OutboundEvent.objects.bulk_create([OutboundEvent(type="test.ping", payload={}, dedup_key="k1")])


def test_suppress_outbound_events_is_scoped() -> None:
    """The context variable is set inside the block, reset after it, and reset after an error."""
    assert is_outbound_events_suppressed() is False
    with suppress_outbound_events():
        assert is_outbound_events_suppressed() is True
    assert is_outbound_events_suppressed() is False
    with pytest.raises(RuntimeError), suppress_outbound_events():
        raise RuntimeError("boom")
    assert is_outbound_events_suppressed() is False


@pytest.mark.parametrize("name", ["httpx", "httpcore"])
def test_http_client_loggers_are_warning_level(name: str) -> None:
    """httpx and httpcore log full URLs at INFO and DEBUG, so they must stay at WARNING."""
    assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


def test_rotate_encrypted_fields_covers_destination_credentials() -> None:
    """The key-rotation command finds the credential column."""
    from common.management.commands.rotate_encrypted_fields import encrypted_fields

    found = {f"{model._meta.label}.{field.name}" for model, field in encrypted_fields()}
    assert "webhooks.Destination.credentials" in found
