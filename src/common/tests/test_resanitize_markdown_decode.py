"""``resanitize_markdown --decode-entities`` (#1772): undo the entities the old sanitizer wrote."""

import datetime as dt
import io

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from events.models import Event, Organization

pytestmark = pytest.mark.django_db

OLD = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
CUTOFF = "2026-06-01T00:00:00+00:00"
NEW = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)

ACCEPT = [
    ("Tom &amp; Jerry", "Tom & Jerry"),
    ("&gt; quote", "> quote"),
    ("[l](http://a?x=1&amp;y=2)", "[l](http://a?x=1&y=2)"),
    ("AT&amp;T", "AT&T"),
    ("a &lt; b", "a < b"),
    ("<b>a</b> &amp; b", "<b>a</b> & b"),
]
LEAVE = [
    "&lt;b&gt;bold&lt;/b&gt;",
    "&amp;lt;b&amp;gt;",
    "&amp;amp;",
    "&lt;script&gt;x&lt;/script&gt;",
    "&amp;copy; 2026",
]


def _event(organization: Organization, slug: str, stored: str, when: dt.datetime = OLD) -> Event:
    """Create an event, then force the legacy value and the timestamp past ``pre_save`` and ``auto_now``."""
    event = Event.objects.create(organization=organization, name=slug, slug=slug, start=timezone.now())
    Event.objects.filter(pk=event.pk).update(description=stored, updated_at=when)
    return event


def _run(*args: str) -> str:
    out = io.StringIO()
    call_command("resanitize_markdown", "--model", "events.Event", *args, stdout=out)
    return out.getvalue()


def _description(event: Event) -> str | None:
    return Event.objects.values_list("description", flat=True).get(pk=event.pk)


@pytest.mark.parametrize(("stored", "expected"), ACCEPT)
def test_legacy_value_is_decoded(organization: Organization, stored: str, expected: str) -> None:
    event = _event(organization, "e", stored)
    _run("--decode-entities", "--before", CUTOFF)
    assert _description(event) == expected


@pytest.mark.parametrize("stored", LEAVE)
def test_unsafe_value_is_left_alone(organization: Organization, stored: str) -> None:
    event = _event(organization, "e", stored)
    _run("--decode-entities", "--before", CUTOFF)
    assert _description(event) == stored


def test_rows_after_the_cutoff_are_left_alone(organization: Organization) -> None:
    old = _event(organization, "old", "Tom &amp; Jerry")
    new = _event(organization, "new", "Tom &amp; Jerry", NEW)
    _run("--decode-entities", "--before", CUTOFF)
    assert _description(old) == "Tom & Jerry"
    assert _description(new) == "Tom &amp; Jerry"


def test_dry_run_changes_nothing(organization: Organization) -> None:
    event = _event(organization, "e", "Tom &amp; Jerry")
    out = _run("--decode-entities", "--before", CUTOFF, "--dry-run", "--verbose")
    assert _description(event) == "Tom &amp; Jerry"
    assert f"Event(pk={event.pk}).description" in out
    assert "Jerry" not in out


def test_second_run_is_a_no_op_and_updated_at_is_kept(organization: Organization) -> None:
    event = _event(organization, "e", "Tom &amp; Jerry")
    _run("--decode-entities", "--before", CUTOFF)
    assert Event.objects.get(pk=event.pk).updated_at == OLD
    out = _run("--decode-entities", "--before", CUTOFF, "--verbose")
    assert "0 fields changed" in out
    assert _description(event) == "Tom & Jerry"


@pytest.mark.parametrize("args", [["--decode-entities"], ["--decode-entities", "--before", "2026-06-01T00:00:00"]])
def test_before_is_required_and_must_be_aware(args: list[str]) -> None:
    with pytest.raises(CommandError):
        _run(*args)


def test_before_is_refused_without_the_flag() -> None:
    with pytest.raises(CommandError):
        _run("--before", CUTOFF)
