"""``resanitize_markdown --decode-entities`` (#1772): undo the entities the old sanitizer wrote."""

import datetime as dt
import io
import typing as t
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from accounts.models import RevelUser
from common.management.commands import resanitize_markdown as command_module
from common.models import Legal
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


def _run_all(*args: str, model: str | None = None) -> str:
    out = io.StringIO()
    extra = ["--model", model] if model else []
    call_command("resanitize_markdown", *extra, *args, stdout=out)
    return out.getvalue()


def _schedule(event: Event) -> list[dict[str, t.Any]]:
    return t.cast(list[dict[str, t.Any]], Event.objects.values_list("schedule", flat=True).get(pk=event.pk))


def _event_with_schedule(organization: Organization, slug: str, descriptions: list[str | None]) -> Event:
    """An old event whose schedule items hold the forced legacy descriptions (validation bypassed)."""
    event = _event(organization, slug, "plain")
    items = [
        {"title": f"s{i}", "description": d, "offset_minutes": i, "duration_minutes": None, "location": None}
        for i, d in enumerate(descriptions)
    ]
    Event.objects.filter(pk=event.pk).update(schedule=items)
    return event


def test_concurrent_edit_is_not_overwritten(organization: Organization) -> None:
    event = _event(organization, "e", "Tom &amp; Jerry")
    real = command_module.decoded_if_safe
    calls: list[str] = []

    def racing(stored: str) -> str | None:
        if not calls:  # the first call happens while the row is being read
            Event.objects.filter(pk=event.pk).update(description="edited meanwhile")
        calls.append(stored)
        return real(stored)

    with patch.object(command_module, "decoded_if_safe", racing):
        out = _run("--decode-entities", "--before", CUTOFF)
    assert _description(event) == "edited meanwhile"
    assert "0 fields changed" in out


@pytest.mark.parametrize("plain", [True, False])
def test_resave_of_the_same_text_during_the_run_is_not_decoded(organization: Organization, plain: bool) -> None:
    """A save during the run that writes the same text moves updated_at: the text is post-deploy text now.

    The save happens while the pass under test reads the row, so the read filter has already selected it and
    only the write guard can stop the decode.
    """
    text = "Q&amp;A as typed"
    event = _event(organization, "e", text) if plain else _event_with_schedule(organization, "s", [text])
    real = command_module.decoded_if_safe

    def racing(stored: str) -> str | None:
        if stored == text:
            Event.objects.filter(pk=event.pk).update(updated_at=NEW)
        return real(stored)

    with patch.object(command_module, "decoded_if_safe", racing):
        out = _run("--decode-entities", "--before", CUTOFF)
    stored = _description(event) if plain else _schedule(event)[0]["description"]
    assert stored == text
    assert "1 rows changed during the run, left unchanged" in out


def test_before_must_not_be_in_the_future() -> None:
    with pytest.raises(CommandError, match="future"):
        _run("--decode-entities", "--before", "2999-01-01T00:00:00+00:00")


def test_schedule_description_is_decoded(organization: Organization) -> None:
    event = _event_with_schedule(organization, "e", ["Q&amp;A", "&lt;script&gt;", None, "plain"])
    out = _run("--decode-entities", "--before", CUTOFF)
    assert [i["description"] for i in _schedule(event)] == ["Q&A", "&lt;script&gt;", None, "plain"]
    assert [i["title"] for i in _schedule(event)] == ["s0", "s1", "s2", "s3"]
    assert "1 fields changed in 1 rows" in out
    assert "1 fields with legacy entities left unchanged" in out


def test_schedule_dry_run_and_cutoff(organization: Organization) -> None:
    old = _event_with_schedule(organization, "old", ["Q&amp;A"])
    new = _event_with_schedule(organization, "new", ["Q&amp;A"])
    Event.objects.filter(pk=new.pk).update(updated_at=NEW)
    out = _run("--decode-entities", "--before", CUTOFF, "--dry-run", "--verbose")
    assert _schedule(old)[0]["description"] == "Q&amp;A"
    assert f"Event(pk={old.pk}).schedule[].description" in out
    assert "Q&" not in out
    _run("--decode-entities", "--before", CUTOFF)
    assert _schedule(old)[0]["description"] == "Q&A"
    assert _schedule(new)[0]["description"] == "Q&amp;A"


def test_model_filter_limits_schedule_walk(organization: Organization) -> None:
    event = _event_with_schedule(organization, "e", ["Q&amp;A"])
    _run_all("--decode-entities", "--before", CUTOFF, model="accounts.RevelUser")
    assert _schedule(event)[0]["description"] == "Q&amp;A"
    _run_all("--decode-entities", "--before", CUTOFF, model="events.Event")
    assert _schedule(event)[0]["description"] == "Q&A"


def test_model_without_updated_at_is_skipped_unless_named(django_user_model: type[RevelUser]) -> None:
    user = django_user_model.objects.create_user(username="tj", email="tj@example.com", password="pw")
    django_user_model.objects.filter(pk=user.pk).update(bio="Tom &amp; Jerry")
    out = _run_all("--decode-entities", "--before", CUTOFF, model="accounts.RevelUser")
    assert "skipped: no updated_at field (name it with --model to process all rows)" not in out
    assert django_user_model.objects.get(pk=user.pk).bio == "Tom & Jerry"
    django_user_model.objects.filter(pk=user.pk).update(bio="Tom &amp; Jerry")
    out = _run_all("--decode-entities", "--before", CUTOFF)
    assert "skipped: no updated_at field (name it with --model to process all rows)" in out
    assert django_user_model.objects.get(pk=user.pk).bio == "Tom &amp; Jerry"


def test_solo_cache_is_cleared_after_a_real_run() -> None:
    legal = Legal.get_solo()
    Legal.objects.filter(pk=legal.pk).update(terms_and_conditions="Tom &amp; Jerry", updated_at=OLD)
    Legal.clear_cache()
    assert Legal.get_solo().terms_and_conditions == "Tom &amp; Jerry"  # warms the cache
    _run_all("--decode-entities", "--before", CUTOFF, "--dry-run", model="common.Legal")
    assert Legal.get_solo().terms_and_conditions == "Tom &amp; Jerry"
    _run_all("--decode-entities", "--before", CUTOFF, model="common.Legal")
    assert Legal.get_solo().terms_and_conditions == "Tom & Jerry"


def test_counts_and_legacy_left_lines(organization: Organization) -> None:
    _event(organization, "a", "Tom &amp; Jerry")
    _event(organization, "b", "&lt;b&gt;bold&lt;/b&gt;")
    _event(organization, "c", "plain")
    out = _run("--decode-entities", "--before", CUTOFF)
    assert "3 processed, 1 fields changed in 1 rows" in out
    assert "  1 fields with legacy entities left unchanged" in out
    assert "Changed 1 fields in 1 rows (3 rows checked)" in out
    assert "records" not in out
    assert "\n1 fields with legacy entities left unchanged" in out


def test_row_changed_in_a_field_and_its_schedule_counts_once(organization: Organization) -> None:
    event = _event_with_schedule(organization, "both", ["Q&amp;A"])
    Event.objects.filter(pk=event.pk).update(description="Tom &amp; Jerry")
    out = _run("--decode-entities", "--before", CUTOFF)
    assert "Changed 2 fields in 1 rows" in out


def test_skipped_models_are_listed_in_the_summary() -> None:
    out = _run_all("--decode-entities", "--before", CUTOFF, "--dry-run")
    assert "Skipped (no updated_at, run each with --model): accounts.RevelUser" in out


def test_plain_resanitize_of_every_model_skips_abstract_and_migration_models() -> None:
    """MarkdownField also registers abstract models (BaseQuestion) and the migration-state copies built in-process."""
    out = _run_all("--dry-run")
    assert "BaseQuestion" not in out


def test_only_live_models_are_processed() -> None:
    """Abstract models and the migration-state copies built in-process also carry MarkdownFields."""
    from types import SimpleNamespace

    state_copy = SimpleNamespace(_meta=SimpleNamespace(abstract=False, apps=object()))
    abstract = SimpleNamespace(_meta=SimpleNamespace(abstract=True, apps=django_apps))
    assert command_module._is_live_model(Event)
    assert command_module._is_live_model(Legal.history.model)  # history mirrors are decoded too
    assert not command_module._is_live_model(t.cast(t.Any, state_copy))
    assert not command_module._is_live_model(t.cast(t.Any, abstract))


def test_history_rows_are_decoded_but_not_resanitized() -> None:
    """The decode pass fixes history mirrors (a revert must not bring entities back); plain mode leaves them."""
    legal = Legal.get_solo()
    legal.terms_and_conditions = "x"
    legal.save()
    history = Legal.history.model
    row = history.objects.filter(id=legal.pk).latest("history_date")
    history.objects.filter(pk=row.pk).update(terms_and_conditions="Tom &amp; Jerry <!-- c -->", updated_at=OLD)
    _run_all()  # the plain mode would strip the comment if it processed history
    with pytest.raises(CommandError, match="history mirror"):
        _run_all("--dry-run", model="common.HistoricalLegal")
    assert history.objects.get(pk=row.pk).terms_and_conditions == "Tom &amp; Jerry <!-- c -->"
    history.objects.filter(pk=row.pk).update(terms_and_conditions="Tom &amp; Jerry")
    _run_all("--decode-entities", "--before", CUTOFF)
    assert history.objects.get(pk=row.pk).terms_and_conditions == "Tom & Jerry"


def test_plan_history_rows_are_decoded(organization: Organization) -> None:
    """The plan mirror (a TimeStampedModel copy with two markdown fields) goes through the same decode pass."""
    from decimal import Decimal

    from events.models import MembershipSubscriptionPlan, MembershipTier

    tier = MembershipTier.objects.create(organization=organization, name="Pro")
    plan = MembershipSubscriptionPlan.objects.create(
        tier=tier,
        name="Monthly",
        price=Decimal("10.00"),
        currency="EUR",
        period_unit=MembershipSubscriptionPlan.PeriodUnit.MONTH,
        period_count=1,
    )
    history = MembershipSubscriptionPlan.history.model
    row = history.objects.filter(id=plan.pk).latest("history_date")
    history.objects.filter(pk=row.pk).update(description="Q&amp;A <!-- c -->", updated_at=OLD)
    out = _run_all()
    assert "events.HistoricalMembershipSubscriptionPlan: skipped, history mirror" in out
    assert history.objects.get(pk=row.pk).description == "Q&amp;A <!-- c -->"  # plain mode would strip the comment
    with pytest.raises(CommandError, match="history mirror"):
        _run_all(model="events.HistoricalMembershipSubscriptionPlan")
    history.objects.filter(pk=row.pk).update(description="Q&amp;A")
    _run_all("--decode-entities", "--before", CUTOFF)
    assert history.objects.get(pk=row.pk).description == "Q&A"


def test_a_row_raced_in_both_passes_counts_once(organization: Organization) -> None:
    event = _event_with_schedule(organization, "both", ["Q&amp;A item"])
    Event.objects.filter(pk=event.pk).update(description="Q&amp;A desc")
    real = command_module.decoded_if_safe

    def racing(stored: str) -> str | None:  # each pass loses its own race on the same row
        if stored == "Q&amp;A desc":
            Event.objects.filter(pk=event.pk).update(description="edited meanwhile")
        elif stored == "Q&amp;A item":
            Event.objects.filter(pk=event.pk).update(schedule=[])
        return real(stored)

    with patch.object(command_module, "decoded_if_safe", racing):
        out = _run("--decode-entities", "--before", CUTOFF)
    assert "\n1 rows changed during the run, left unchanged" in out
