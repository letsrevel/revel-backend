"""``resanitize_markdown`` plain mode (#1788): streamed, compare-and-set writes that skip ``full_clean``."""

import datetime as dt
import io
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from common.fields import sanitize_markdown
from common.management.commands import resanitize_markdown as command_module
from common.models import Legal
from events.models import Event, Organization

pytestmark = pytest.mark.django_db

OLD = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
DIRTY = "<script>x</script>hi"


def _event(organization: Organization, slug: str, stored: str = DIRTY, **extra: object) -> Event:
    """Create an event, then force the raw value past the field sanitizer and ``auto_now``."""
    event = Event.objects.create(organization=organization, name=slug, slug=slug, start=timezone.now())
    Event.objects.filter(pk=event.pk).update(description=stored, updated_at=OLD, **extra)
    return event


def _run(*args: str) -> str:
    out = io.StringIO()
    call_command("resanitize_markdown", "--model", "events.Event", *args, stdout=out)
    return out.getvalue()


def _description(event: Event) -> str | None:
    return Event.objects.values_list("description", flat=True).get(pk=event.pk)


def test_disallowed_html_is_sanitized(organization: Organization) -> None:
    event = _event(organization, "e")
    out = _run()
    assert _description(event) == "hi"
    assert "Changed 1/1 records" in out


def test_row_failing_full_clean_does_not_stop_the_run(organization: Organization) -> None:
    """REGRESSION: ``save()`` ran ``full_clean``; an event that ends before it starts raised and stopped the run."""
    bad = _event(organization, "a-bad", end=OLD - dt.timedelta(days=1))
    good = _event(organization, "z-good")
    out = _run()
    assert _description(bad) == "hi"
    assert _description(good) == "hi"
    assert "Changed 2/2 records" in out


def test_updated_at_is_not_bumped(organization: Organization) -> None:
    event = _event(organization, "e")
    _run()
    assert Event.objects.values_list("updated_at", flat=True).get(pk=event.pk) == OLD


def test_dry_run_writes_nothing(organization: Organization) -> None:
    event = _event(organization, "e")
    out = _run("--dry-run")
    assert _description(event) == DIRTY
    assert "Would change 1/1 records" in out


def test_row_failing_a_validator_is_written_and_reported(organization: Organization) -> None:
    """No MarkdownField has validators, so the ``description`` field's validator list is patched to fail."""
    event = _event(organization, "e")

    def failing(_value: object) -> None:
        raise ValidationError("too weird")

    field = Event._meta.get_field("description")
    with patch.object(field, "validators", [failing]):
        out = _run()
    assert _description(event) == "hi"
    assert f"events.Event(pk={event.pk}).description: too weird" in out
    assert DIRTY not in out


def test_validator_failure_is_reported_in_a_dry_run(organization: Organization) -> None:
    event = _event(organization, "e")

    def failing(_value: object) -> None:
        raise ValidationError("too weird")

    with patch.object(Event._meta.get_field("description"), "validators", [failing]):
        out = _run("--dry-run")
    assert _description(event) == DIRTY
    assert f"events.Event(pk={event.pk}).description: too weird" in out


def test_row_edited_during_the_run_is_left_unchanged_and_reported(organization: Organization) -> None:
    event = _event(organization, "e")
    real = sanitize_markdown

    def racing(value: str) -> str:
        if value == DIRTY:  # runs while the row is read, before the write
            Event.objects.filter(pk=event.pk).update(description="edited <script>meanwhile</script>")
        return real(value)

    with patch.object(command_module, "sanitize_markdown", racing):
        out = _run()
    assert _description(event) == "edited <script>meanwhile</script>"
    assert "Changed 0/1 records" in out
    assert "1 rows changed during the run, left unchanged" in out


def test_solo_cache_is_cleared_after_a_real_run() -> None:
    """update() skips save(): the singleton's cached copy must not keep serving the old text."""
    legal = Legal.get_solo()
    Legal.objects.filter(pk=legal.pk).update(terms_and_conditions=DIRTY)
    Legal.clear_cache()
    assert Legal.get_solo().terms_and_conditions == DIRTY  # warms the cache

    call_command("resanitize_markdown", "--model", "common.Legal", stdout=io.StringIO())

    assert Legal.get_solo().terms_and_conditions == "hi"
