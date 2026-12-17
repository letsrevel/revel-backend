"""Apply existing email bans again to every spelling of each banned address (manual operator step)."""

import typing as t

from django.core.management.base import BaseCommand, CommandParser

from accounts.service.global_ban_service import SweepRow, sweep_email_bans


class Command(BaseCommand):
    help = (
        "Apply existing email bans again to every account with another spelling of a banned address. "
        "Dry run by default: lists each affected account (id, verified flag, action) and the counts. "
        "Pass --apply to change them. Deactivated accounts get the ban notification."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the --apply and --show-emails flags."""
        parser.add_argument("--apply", action="store_true", help="Change the accounts (default: dry run).")
        parser.add_argument(
            "--show-emails",
            action="store_true",
            help="Also print each account's email (for a human operator; keep it out of shared logs and AI tools).",
        )

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Run the sweep, list the affected accounts, and print the counts."""
        apply: bool = options["apply"]
        rows: list[SweepRow] = []
        counts = sweep_email_bans(apply=apply, report=rows)
        for row in rows:
            email = row.email if options["show_emails"] else "-"
            self.stdout.write(
                f"{row.action}\tuser={row.user_id}\tverified={row.email_verified}"
                f"\tsame_spelling_as_ban={row.same_spelling_as_ban}\temail={email}"
            )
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
