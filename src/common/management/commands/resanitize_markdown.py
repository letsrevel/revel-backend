"""Management command to re-sanitize all MarkdownField content in the database.

Usage:
    python manage.py resanitize_markdown
    python manage.py resanitize_markdown --dry-run
    python manage.py resanitize_markdown --model events.Event

Data fix for #1772 (rows stored with ``&amp;``, ``&lt;`` and ``&gt;`` by the old sanitizer):
    python manage.py resanitize_markdown --decode-entities --before 2026-12-08T12:00:00+00:00 --dry-run
    python manage.py resanitize_markdown --decode-entities --before 2026-12-08T12:00:00+00:00

``--decode-entities`` needs ``--before`` (an aware ISO-8601 datetime, the deploy time of the fix). It touches only
rows with ``updated_at`` before that time. Run it right after the deploy: a row re-saved later without editing its
markdown keeps the legacy entities and is past the cutoff. A row changes only when decoding gives text that the old
sanitizer maps back to the stored value and that the current sanitizer keeps as it is. It writes with ``update()``:
no ``save()``, so no ``full_clean()`` and no ``updated_at`` bump. ``--before`` must not be in the future. The write
checks the stored text and the cutoff again, so a row saved during the run is left unchanged and counted in the
summary. ``--verbose`` prints only ``Model(pk=...).field``.

It also covers markdown stored inside JSON lists (for example the ``description`` of each ``Event.schedule`` item),
registered with ``register_markdown_json_list``. A model without an ``updated_at`` field is skipped, unless
``--model`` names it (then all its rows are processed). After a real run that changed rows, the django-solo cache
of each changed singleton model (e.g. ``Legal``) is cleared. The summary counts fields and rows, and reports the
fields that still hold legacy entities because decoding them is not safe. simple_history mirrors (e.g.
``HistoricalLegal``) are decoded too, with the same cutoff, so a revert to an old version does not bring the
entities back. The plain re-sanitize mode leaves them alone (audit rows keep what was stored) and refuses
``--model`` naming one.

The plain mode streams the rows, then writes each changed row with a compare-and-set ``update()``: no ``save()``, so
no ``full_clean()`` (a legacy row that fails today's validation does not stop the run) and no ``updated_at`` bump. A
row edited during the run is left unchanged and counted. A new value that fails a field validator is still written;
the summary lists it as ``app.Model(pk=...).field: messages`` (never the content). ``--dry-run`` reports the same.
``update()`` also skips signals: no simple_history row is written for the change (a later revert still goes through
the field's sanitizer on save), and the django-solo cache of a changed singleton is cleared by hand.
"""

import dataclasses as dc
import datetime as dt
import functools
import re
import typing as t

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import models
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from simple_history.models import HistoricalChanges
from solo.models import SingletonModel

from common.fields import get_markdown_field_registry, get_markdown_json_list_registry, sanitize_markdown
from common.sanitizers import sanitize_html

_LEGACY_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|#39|#x27);")
_LEGACY_ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'", "&#x27;": "'"}


def decode_legacy_entities(value: str) -> str:
    """Decode only the entities the old sanitizer wrote, in one pass (``&amp;lt;`` becomes ``&lt;``)."""
    return _LEGACY_ENTITY_RE.sub(lambda match: _LEGACY_ENTITIES[match.group()], value)


def decoded_if_safe(stored: str) -> str | None:
    """Return the decoded text when it is a safe, exact undo of the old sanitizer, else ``None``."""
    decoded = decode_legacy_entities(stored)
    if decoded == stored or sanitize_html(decoded) != stored or sanitize_markdown(decoded) != decoded:
        return None
    return decoded


@dc.dataclass
class _DecodeTally:
    """Counts of one decode pass (a model, or the whole run)."""

    processed: int = 0
    fields: int = 0
    legacy_left: int = 0
    raced: set[tuple[str, t.Any]] = dc.field(default_factory=set)  # rows changed during the run: not written
    # ponytail: holds every changed (model label, pk) of the run to count rows once; fine for a one-off pass.
    changed: set[tuple[str, t.Any]] = dc.field(default_factory=set)

    @property
    def rows(self) -> int:
        """Changed rows: a row changed in a plain field and in a JSON list counts once."""
        return len(self.changed)

    def add(self, other: "_DecodeTally") -> None:
        """Add another tally into this one."""
        self.processed += other.processed
        self.changed |= other.changed
        self.fields += other.fields
        self.legacy_left += other.legacy_left
        self.raced |= other.raced


@dc.dataclass
class _PlainTally:
    """What the plain mode reports at the end: raced rows and fields that fail validation."""

    raced: list[str] = dc.field(default_factory=list)
    failures: list[str] = dc.field(default_factory=list)


def _is_live_model(model_class: type[models.Model]) -> bool:
    """Models whose rows to process: not abstract (MarkdownField registers those) and not a migration-state copy.

    MarkdownField leaves the copies out of its registry; the check here also guards the writer.

    simple_history mirrors pass: the decode pass fixes them too; the plain mode drops them with ``_is_history``.
    """
    return not model_class._meta.abstract and model_class._meta.apps is apps


def _is_history(model_class: type[models.Model]) -> bool:
    """A simple_history audit mirror (``HistoricalLegal``, ...)."""
    return issubclass(model_class, HistoricalChanges)


def _unchanged_since_read(
    model_class: type[models.Model], pk: t.Any, old: dict[str, t.Any], before: dt.datetime
) -> models.QuerySet[t.Any]:
    """The row, only if it still holds what was read and (with ``updated_at``) is still older than the cutoff.

    With ``updated_at``, a save during the run is never overwritten, even one that wrote the same text (it is
    post-deploy text now). Without it (a model named with ``--model``) only a save that changed the text is seen.
    """
    queryset = model_class._default_manager.filter(pk=pk, **old)
    if _has_updated_at(model_class):
        queryset = queryset.filter(updated_at__lt=before)
    return queryset


@functools.cache
def _has_updated_at(model_class: type[models.Model]) -> bool:
    return any(f.name == "updated_at" for f in model_class._meta.get_fields())


def _label(model_class: type[models.Model]) -> str:
    return f"{model_class._meta.app_label}.{model_class.__name__}"


def _is_left_legacy(value: str | None) -> bool:
    """True when a non-empty value still holds legacy entities (and so was not decoded)."""
    return bool(value) and _LEGACY_ENTITY_RE.search(value or "") is not None


class Command(BaseCommand):
    """Re-sanitize all MarkdownField content in the database."""

    help = "Re-sanitize all MarkdownField content using the current sanitization rules"

    def add_arguments(self, parser: CommandParser) -> None:
        """Add command arguments."""
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be changed without making changes",
        )
        parser.add_argument(
            "--model",
            type=str,
            help="Only process a specific model (format: app_label.ModelName)",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Show before/after for each changed field",
        )
        parser.add_argument(
            "--decode-entities",
            action="store_true",
            help="Data fix (#1772): decode the entities the old sanitizer wrote. Needs --before",
        )
        parser.add_argument(
            "--before",
            type=str,
            help="With --decode-entities: only rows with updated_at before this aware ISO-8601 datetime",
        )

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Execute the command."""
        dry_run = options["dry_run"]
        verbose = options["verbose"]
        target = options.get("model")
        before = self._parse_before(options.get("before"), options["decode_entities"])

        registry = self._get_registry(target, allow_json_only=before is not None)
        json_registry = self._json_registry(target) if before is not None else {}
        if not registry and not json_registry:
            return
        if before is None and target and any(_is_history(model_class) for model_class in registry):
            raise CommandError(f"{target} is a history mirror: audit rows are not re-sanitized")

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN - No changes will be made\n"))

        if before is not None:
            self._run_decode(registry, json_registry, before, dry_run, verbose, named=bool(target))
            return

        total_processed = 0
        total_changed = 0
        plain = _PlainTally()
        for model_class, field_names in registry.items():
            if _is_history(model_class):
                self.stdout.write(f"\n{_label(model_class)}: skipped, history mirror (audit rows are not re-sanitized)")
                continue
            processed, changed = self._process_model(model_class, field_names, dry_run, verbose, plain)
            total_processed += processed
            total_changed += changed
        self._print_summary(total_processed, total_changed, dry_run, plain)

    def _run_decode(
        self,
        registry: dict[type[models.Model], list[str]],
        json_registry: dict[type[models.Model], list[tuple[str, str]]],
        before: dt.datetime,
        dry_run: bool,
        verbose: bool,
        named: bool,
    ) -> None:
        """Decode every registered model, then clear the solo caches of the singletons that changed."""
        total = _DecodeTally()
        changed_models: list[type[models.Model]] = []
        skipped: list[str] = []
        for model_class in [*registry, *(m for m in json_registry if m not in registry)]:
            fields = registry.get(model_class, [])
            json_fields = json_registry.get(model_class, [])
            names = [*fields, *(f"{f}[].{k}" for f, k in json_fields)]
            self.stdout.write(f"\n{_label(model_class)} ({', '.join(names)})")
            if not _has_updated_at(model_class):
                if not named:
                    self.stdout.write("  skipped: no updated_at field (name it with --model to process all rows)")
                    skipped.append(_label(model_class))
                    continue
                self.stdout.write("  no updated_at field: all rows are processed")
            tally = self._decode_one(model_class, fields, json_fields, before, dry_run, verbose)
            self.stdout.write(f"  {tally.processed} processed, {tally.fields} fields changed in {tally.rows} rows")
            if tally.legacy_left:
                self.stdout.write(f"  {tally.legacy_left} fields with legacy entities left unchanged")
            if tally.raced:
                self.stdout.write(f"  {len(tally.raced)} rows changed during the run, left unchanged")
            if tally.rows:
                changed_models.append(model_class)
            total.add(tally)
        self._finish_decode(total, changed_models, skipped, dry_run)

    def _finish_decode(
        self, total: _DecodeTally, changed_models: list[type[models.Model]], skipped: list[str], dry_run: bool
    ) -> None:
        """Clear the solo caches of the singletons that changed, then print the summary."""
        if not dry_run:
            for model_class in changed_models:
                if issubclass(model_class, SingletonModel):
                    model_class.clear_cache()
        action = "Would change" if dry_run else "Changed"
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(f"{action} {total.fields} fields in {total.rows} rows ({total.processed} rows checked)")
        )
        self.stdout.write(f"{total.legacy_left} fields with legacy entities left unchanged")
        if total.raced:
            self.stdout.write(f"{len(total.raced)} rows changed during the run, left unchanged")
        if skipped:
            self.stdout.write(
                self.style.WARNING(f"Skipped (no updated_at, run each with --model): {', '.join(skipped)}")
            )

    def _decode_one(
        self,
        model_class: type[models.Model],
        fields: list[str],
        json_fields: list[tuple[str, str]],
        before: dt.datetime,
        dry_run: bool,
        verbose: bool,
    ) -> _DecodeTally:
        """Decode the plain markdown fields and the markdown inside JSON lists of one model."""
        tally = _DecodeTally()
        if fields:
            tally.add(self._decode_model(model_class, fields, before, dry_run, verbose))
        for field_name, key in json_fields:
            json_tally = self._decode_json_list(model_class, field_name, key, before, dry_run, verbose)
            if tally.processed:
                json_tally.processed = 0  # the same rows were already counted
            tally.add(json_tally)
        return tally

    @staticmethod
    def _parse_before(raw: str | None, decode_entities: bool) -> dt.datetime | None:
        """Validate the --decode-entities / --before pair; return the cutoff (``None`` in the old mode)."""
        if not decode_entities:
            if raw:
                raise CommandError("--before only works with --decode-entities")
            return None
        if not raw:
            raise CommandError("--decode-entities needs --before <aware ISO-8601 datetime>")
        try:
            before = parse_datetime(raw)
        except ValueError:
            before = None
        if before is None or before.tzinfo is None or before.utcoffset() is None:
            raise CommandError("--before must be an aware ISO-8601 datetime, e.g. 2026-12-08T12:00:00+00:00")
        if before > timezone.now():  # a save during the run would still be "before" it and could be decoded
            raise CommandError("--before must not be in the future")
        return before

    @staticmethod
    def _decode_queryset(
        model_class: type[models.Model], field_names: list[str], before: dt.datetime
    ) -> models.QuerySet[t.Any]:
        """Rows to decode: those older than the cutoff, or all rows for a model without ``updated_at``."""
        queryset = model_class._default_manager.order_by()  # ordering is not needed for the stream
        if _has_updated_at(model_class):
            queryset = queryset.filter(updated_at__lt=before)
        return queryset.only("pk", *field_names)

    def _decode_model(
        self,
        model_class: type[models.Model],
        field_names: list[str],
        before: dt.datetime,
        dry_run: bool,
        verbose: bool,
    ) -> _DecodeTally:
        """Decode legacy entities for the rows of one model; never prints field contents."""
        tally = _DecodeTally()
        queryset = self._decode_queryset(model_class, field_names, before)
        # Read-only stream first, writes after it: no commit while the cursor is open (docs/engineering-notes.md).
        # ponytail: keeps the pending changes in memory; fine for a one-off pass, batch by pk if a table gets huge.
        pending: list[tuple[t.Any, dict[str, str], dict[str, str]]] = []
        for row in queryset.iterator(chunk_size=500):
            tally.processed += 1
            old, changes, left = self._decode_row(row, field_names)
            tally.legacy_left += left
            if changes:
                pending.append((row.pk, old, changes))
        for pk, old, changes in pending:
            # Write only if the row still holds what was read: an edit made during the run is never overwritten.
            if not dry_run and not _unchanged_since_read(model_class, pk, old, before).update(**changes):
                tally.raced.add((_label(model_class), pk))
                continue
            tally.changed.add((_label(model_class), pk))
            tally.fields += len(changes)
            if verbose:
                for name in changes:
                    self.stdout.write(f"    {model_class.__name__}(pk={pk}).{name}")
        return tally

    @staticmethod
    def _decode_row(row: models.Model, field_names: list[str]) -> tuple[dict[str, str], dict[str, str], int]:
        """Return ``(old values, decoded values, legacy-left count)`` for the fields of one row."""
        old: dict[str, str] = {}
        changes: dict[str, str] = {}
        left = 0
        for name in field_names:
            value = getattr(row, name)
            decoded = decoded_if_safe(value) if value else None
            if decoded is not None:
                old[name] = value
                changes[name] = decoded
            elif _is_left_legacy(value):
                left += 1
        return old, changes, left

    @staticmethod
    def _decode_items(items: list[t.Any], key: str) -> tuple[list[t.Any], int, int]:
        """Decode ``key`` in each dict item; return ``(new_items, decoded_count, legacy_left_count)``."""
        new_items: list[t.Any] = []
        decoded_count = left = 0
        for item in items:
            value = item.get(key) if isinstance(item, dict) else None
            decoded = decoded_if_safe(value) if isinstance(value, str) and value else None
            if decoded is not None:
                new_items.append({**item, key: decoded})
                decoded_count += 1
            else:
                new_items.append(item)
                left += _is_left_legacy(value) if isinstance(value, str) else 0
        return new_items, decoded_count, left

    def _decode_json_list(
        self,
        model_class: type[models.Model],
        field_name: str,
        key: str,
        before: dt.datetime,
        dry_run: bool,
        verbose: bool,
    ) -> _DecodeTally:
        """Decode ``key`` of each dict in a JSON list field; the whole list is written back with compare-and-set."""
        tally = _DecodeTally()
        queryset = self._decode_queryset(model_class, [field_name], before)
        pending: list[tuple[t.Any, list[t.Any], list[t.Any], int]] = []
        for row in queryset.iterator(chunk_size=500):
            tally.processed += 1
            items = getattr(row, field_name)
            if not isinstance(items, list):
                continue
            new_items, decoded_count, left = self._decode_items(items, key)
            tally.legacy_left += left
            if decoded_count:
                pending.append((row.pk, items, new_items, decoded_count))
        for pk, old_items, new_items, decoded_count in pending:
            unchanged = _unchanged_since_read(model_class, pk, {field_name: old_items}, before)
            if not dry_run and not unchanged.update(**{field_name: new_items}):
                tally.raced.add((_label(model_class), pk))
                continue
            tally.changed.add((_label(model_class), pk))
            tally.fields += decoded_count
            if verbose:
                self.stdout.write(f"    {model_class.__name__}(pk={pk}).{field_name}[].{key}")
        return tally

    def _get_registry(
        self, target_model: str | None, allow_json_only: bool = False
    ) -> dict[type[models.Model], list[str]]:
        """Get the registry, optionally filtered to a specific model."""
        registry = get_markdown_field_registry()

        if not registry:
            self.stdout.write(self.style.WARNING("No models with MarkdownField found"))
            return {}

        if not target_model:
            return {model: fields for model, fields in registry.items() if _is_live_model(model)}

        try:
            app_label, model_name = target_model.split(".")
            model_class = apps.get_model(app_label, model_name)
        except (ValueError, LookupError) as e:
            self.stderr.write(self.style.ERROR(f"Invalid model: {target_model} - {e}"))
            return {}

        if model_class not in registry:
            if not (allow_json_only and model_class in get_markdown_json_list_registry()):
                self.stderr.write(self.style.ERROR(f"{target_model} has no MarkdownFields"))
            return {}

        return {model_class: registry[model_class]}

    @staticmethod
    def _json_registry(target_model: str | None) -> dict[type[models.Model], list[tuple[str, str]]]:
        """The markdown-in-JSON-list registry, filtered like ``--model``."""
        registry = get_markdown_json_list_registry()
        if not target_model:
            return registry
        try:
            app_label, model_name = target_model.split(".")
            model_class = apps.get_model(app_label, model_name)
        except ValueError, LookupError:
            return {}
        return {model_class: registry[model_class]} if model_class in registry else {}

    def _process_model(
        self,
        model_class: type[models.Model],
        field_names: list[str],
        dry_run: bool,
        verbose: bool,
        tally: _PlainTally,
    ) -> tuple[int, int]:
        """Re-sanitize the rows of one model; return ``(processed, changed)``."""
        label = _label(model_class)
        self.stdout.write(f"\n{label} ({', '.join(field_names)})")

        processed = 0
        changed = 0
        # Read-only stream first, writes after it: no commit while the cursor is open (docs/engineering-notes.md).
        # ponytail: keeps the pending changes in memory; fine for a one-off pass, batch by pk if a table gets huge.
        pending: list[tuple[t.Any, dict[str, tuple[str, str]]]] = []
        queryset = model_class._default_manager.order_by().only("pk", *field_names)
        for row in queryset.iterator(chunk_size=500):
            processed += 1
            changes = self._sanitize_row(row, field_names)
            if changes:
                pending.append((row.pk, changes))

        for pk, changes in pending:
            # Compare-and-set: an edit made during the run is never overwritten. update() skips save(), so no
            # full_clean() (a legacy row that fails today's validation must not stop the run) and no updated_at bump.
            if not dry_run:
                old_values = {name: old for name, (old, _new) in changes.items()}
                new_values = {name: new for name, (_old, new) in changes.items()}
                if not model_class._default_manager.filter(pk=pk, **old_values).update(**new_values):
                    tally.raced.append(f"{label}(pk={pk})")
                    continue
            changed += 1
            tally.failures.extend(self._validator_failures(model_class, pk, changes))
            if verbose:
                self._print_changes(model_class.__name__, pk, changes)

        if changed and not dry_run and issubclass(model_class, SingletonModel):
            model_class.clear_cache()  # update() skips save(), which is what refreshes the django-solo cache
        self.stdout.write(f"  {processed} processed, {changed} changed")
        return processed, changed

    @staticmethod
    def _sanitize_row(row: models.Model, field_names: list[str]) -> dict[str, tuple[str, str]]:
        """Sanitize fields and return dict of changes: {field: (old, new)}."""
        changes: dict[str, tuple[str, str]] = {}
        for field_name in field_names:
            old_value = getattr(row, field_name)
            if old_value is None:
                continue
            new_value = sanitize_markdown(old_value)
            if old_value != new_value:
                changes[field_name] = (old_value, new_value)
        return changes

    @staticmethod
    def _validator_failures(
        model_class: type[models.Model], pk: t.Any, changes: dict[str, tuple[str, str]]
    ) -> list[str]:
        """Report lines for new values that fail the field validators. The row is still written; no content shown."""
        failures: list[str] = []
        for name, (_old, new) in changes.items():
            try:
                t.cast("models.Field[t.Any, t.Any]", model_class._meta.get_field(name)).run_validators(new)
            except ValidationError as exc:
                failures.append(f"{_label(model_class)}(pk={pk}).{name}: {'; '.join(exc.messages)}")
        return failures

    def _print_changes(self, model_name: str, pk: t.Any, changes: dict[str, tuple[str, str]]) -> None:
        """Print changes for a row."""
        for field_name, (old, new) in changes.items():
            self.stdout.write(f"    {model_name}(pk={pk}).{field_name}")
            self.stdout.write(f"      OLD: {self._truncate(old)}")
            self.stdout.write(f"      NEW: {self._truncate(new)}")

    def _truncate(self, value: str, max_len: int = 80) -> str:
        """Truncate string for display."""
        value = value.replace("\n", "\\n")
        return value[:max_len] + "..." if len(value) > max_len else value

    def _print_summary(self, processed: int, changed: int, dry_run: bool, tally: _PlainTally) -> None:
        """Print final summary."""
        action = "Would change" if dry_run else "Changed"
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"{action} {changed}/{processed} records"))
        if tally.raced:
            self.stdout.write(f"{len(tally.raced)} rows changed during the run, left unchanged")
        if tally.failures:
            self.stdout.write(
                self.style.WARNING(f"{len(tally.failures)} fields fail validation after sanitizing (written anyway):")
            )
            for line in tally.failures:
                self.stdout.write(f"  {line}")
