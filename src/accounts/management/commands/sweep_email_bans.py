"""Apply existing email bans again to every spelling of each banned address (manual operator step)."""

import typing as t

from django.core.management.base import BaseCommand, CommandParser

from accounts.service.global_ban_service import sweep_email_bans


class Command(BaseCommand):
    help = (
        "Apply existing email bans again to every account with another spelling of a banned address. "
        "Dry run by default (prints counts only); pass --apply to deactivate."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the --apply flag."""
        parser.add_argument("--apply", action="store_true", help="Deactivate the accounts (default: dry run).")

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Run the sweep and print the count."""
        apply: bool = options["apply"]
        counts = sweep_email_bans(apply=apply)
        if apply:
            self.stdout.write(
                f"Deactivated {counts.deactivated} account(s); revoked credentials of "
                f"{counts.revoked} inactive account(s)."
            )
        else:
            self.stdout.write(
                f"Would deactivate {counts.deactivated} account(s) and revoke credentials of "
                f"{counts.revoked} inactive account(s)."
            )
