"""Run the day member clean-up for one event (#2072), for end-to-end tests and support."""

import typing as t
from uuid import UUID

from django.core.management.base import BaseCommand
from django.utils import timezone

from events.service import day_member_service


class Command(BaseCommand):
    """Delete the data of persons who did not check in, for one event."""

    help = "Delete the due data of day members of one event"

    def add_arguments(self, parser: t.Any) -> None:
        """Add command arguments.

        Args:
            parser: The argument parser.
        """
        parser.add_argument("--event", type=UUID, required=True, help="ID of the event.")
        parser.add_argument(
            "--ignore-retention", action="store_true", help="Delete now, also when the event is not over."
        )

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Run the clean-up and print the count.

        Args:
            args: Positional arguments.
            options: Keyword arguments from command line.
        """
        erased = day_member_service.erase_due(
            timezone.now(), event_id=options["event"], ignore_retention=options["ignore_retention"]
        )
        self.stdout.write(f"Changed rows: {len(erased)}")
