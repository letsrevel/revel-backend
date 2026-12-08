"""Management command to re-sanitize all MarkdownField content in the database.

Usage:
    python manage.py resanitize_markdown
    python manage.py resanitize_markdown --dry-run
    python manage.py resanitize_markdown --model events.Event

Data fix for #1772 (rows stored with ``&amp;``, ``&lt;`` and ``&gt;`` by the old sanitizer):
    python manage.py resanitize_markdown --decode-entities --before 2026-12-08T12:00:00+00:00 --dry-run
    python manage.py resanitize_markdown --decode-entities --before 2026-12-08T12:00:00+00:00

``--decode-entities`` needs ``--before`` (an aware ISO-8601 datetime, the deploy time of the fix). It touches only
rows with ``updated_at`` before that time. A row changes only when decoding gives text that the old sanitizer maps
back to the stored value and that the current sanitizer keeps as it is. It writes with ``update()``: no ``save()``,
so no ``full_clean()`` and no ``updated_at`` bump. ``--verbose`` prints only ``Model(pk=...).field``.
"""

import datetime as dt
import re
import typing as t

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import models
from django.utils.dateparse import parse_datetime

from common.fields import get_markdown_field_registry, sanitize_markdown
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
        before = self._parse_before(options.get("before"), options["decode_entities"])

        registry = self._get_registry(options.get("model"))
        if not registry:
            return

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN - No changes will be made\n"))

        total_processed = 0
        total_changed = 0

        for model_class, field_names in registry.items():
            if before is not None:
                processed, changed = self._decode_model(model_class, field_names, before, dry_run, verbose)
            else:
                processed, changed = self._process_model(model_class, field_names, dry_run, verbose)
            total_processed += processed
            total_changed += changed

        self._print_summary(total_processed, total_changed, dry_run)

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
        return before

    def _decode_model(
        self,
        model_class: type[models.Model],
        field_names: list[str],
        before: dt.datetime,
        dry_run: bool,
        verbose: bool,
    ) -> tuple[int, int]:
        """Decode legacy entities for the rows of one model; never prints field contents."""
        label = f"{model_class._meta.app_label}.{model_class.__name__}"
        self.stdout.write(f"\n{label} ({', '.join(field_names)})")
        queryset = model_class._default_manager.all()
        only = ["pk", *field_names]
        if any(f.name == "updated_at" for f in model_class._meta.get_fields()):
            queryset = queryset.filter(updated_at__lt=before)
            only.append("updated_at")
        else:
            self.stdout.write("  no updated_at field: all rows are processed")
        processed = changed = 0
        # Read-only stream first, writes after it: no commit while the cursor is open (docs/engineering-notes.md).
        # ponytail: keeps the pending changes in memory; fine for a one-off pass, batch by pk if a table gets huge.
        pending: list[tuple[t.Any, dict[str, str], dict[str, str]]] = []
        for row in queryset.only(*only).iterator(chunk_size=500):
            processed += 1
            old: dict[str, str] = {}
            changes: dict[str, str] = {}
            for name in field_names:
                value = getattr(row, name)
                decoded = decoded_if_safe(value) if value else None
                if decoded is not None:
                    old[name] = value
                    changes[name] = decoded
            if changes:
                pending.append((row.pk, old, changes))
        for pk, old, changes in pending:
            # Write only if the row still holds what was read: an edit made during the run is never overwritten.
            if not dry_run and not model_class._default_manager.filter(pk=pk, **old).update(**changes):
                continue
            changed += len(changes)
            if verbose:
                for name in changes:
                    self.stdout.write(f"    {model_class.__name__}(pk={pk}).{name}")
        self.stdout.write(f"  {processed} processed, {changed} fields changed")
        return processed, changed

    def _get_registry(self, target_model: str | None) -> dict[type[models.Model], list[str]]:
        """Get the registry, optionally filtered to a specific model."""
        registry = get_markdown_field_registry()

        if not registry:
            self.stdout.write(self.style.WARNING("No models with MarkdownField found"))
            return {}

        if not target_model:
            return registry

        try:
            app_label, model_name = target_model.split(".")
            model_class = apps.get_model(app_label, model_name)
        except (ValueError, LookupError) as e:
            self.stderr.write(self.style.ERROR(f"Invalid model: {target_model} - {e}"))
            return {}

        if model_class not in registry:
            self.stderr.write(self.style.ERROR(f"{target_model} has no MarkdownFields"))
            return {}

        return {model_class: registry[model_class]}

    def _process_model(
        self,
        model_class: type[models.Model],
        field_names: list[str],
        dry_run: bool,
        verbose: bool,
    ) -> tuple[int, int]:
        """Process all instances of a model."""
        label = f"{model_class._meta.app_label}.{model_class.__name__}"
        self.stdout.write(f"\n{label} ({', '.join(field_names)})")

        processed = 0
        changed = 0

        for instance in model_class.objects.all():  # type: ignore[attr-defined]
            processed += 1
            changes = self._sanitize_instance(instance, field_names)

            if not changes:
                continue

            changed += 1
            if verbose:
                self._print_changes(instance, changes)
            if not dry_run:
                instance.save(update_fields=list(changes.keys()))

        self.stdout.write(f"  {processed} processed, {changed} changed")
        return processed, changed

    def _sanitize_instance(
        self,
        instance: models.Model,
        field_names: list[str],
    ) -> dict[str, tuple[str, str]]:
        """Sanitize fields and return dict of changes: {field: (old, new)}."""
        changes: dict[str, tuple[str, str]] = {}

        for field_name in field_names:
            old_value = getattr(instance, field_name)
            if old_value is None:
                continue

            new_value = sanitize_markdown(old_value)
            if old_value != new_value:
                changes[field_name] = (old_value, new_value)
                setattr(instance, field_name, new_value)

        return changes

    def _print_changes(
        self,
        instance: models.Model,
        changes: dict[str, tuple[str, str]],
    ) -> None:
        """Print changes for an instance."""
        for field_name, (old, new) in changes.items():
            self.stdout.write(f"    {instance._meta.model.__name__}(pk={instance.pk}).{field_name}")
            self.stdout.write(f"      OLD: {self._truncate(old)}")
            self.stdout.write(f"      NEW: {self._truncate(new)}")

    def _truncate(self, value: str, max_len: int = 80) -> str:
        """Truncate string for display."""
        value = value.replace("\n", "\\n")
        return value[:max_len] + "..." if len(value) > max_len else value

    def _print_summary(self, processed: int, changed: int, dry_run: bool) -> None:
        """Print final summary."""
        action = "Would change" if dry_run else "Changed"
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"{action} {changed}/{processed} records"))
