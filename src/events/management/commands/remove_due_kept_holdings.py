"""Count, or remove, the kept tickets and passes of erased accounts whose 120 days are over (#2100)."""

import dataclasses
import typing as t
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from events.service import kept_holdings_cleanup


class Command(BaseCommand):
    """Print counts only. Nothing is deleted without ``--apply``."""

    help = "Count the due tickets and passes of erased accounts; with --apply, remove them"

    def add_arguments(self, parser: t.Any) -> None:
        """Add command arguments.

        Args:
            parser: The argument parser.
        """
        parser.add_argument("--apply", action="store_true", help="Remove the due rows. Without it, only count.")
        parser.add_argument("--user", type=UUID, default=None, help="ID of one erased account.")

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Print what is due and, with ``--apply``, remove it.

        Args:
            args: Positional arguments.
            options: Keyword arguments from command line.
        """
        now = timezone.now()
        report = kept_holdings_cleanup.report_due_holdings(now, user_id=options["user"])
        for name, value in dataclasses.asdict(report).items():
            self.stdout.write(f"{name}: {value}")
        if not options["apply"]:
            self.stdout.write("Nothing was removed. Use --apply to remove.")
            return
        result = kept_holdings_cleanup.remove_due_kept_holdings(now, user_id=options["user"])
        self.stdout.write(f"Removed: {dataclasses.asdict(result)}")
        if result.failed:
            raise CommandError(f"{result.failed} accounts failed; see the log.")
