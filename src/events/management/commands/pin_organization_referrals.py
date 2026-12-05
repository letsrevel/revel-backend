"""Post-rollout pass of the ``Organization.referral`` backfill (#1669).

During a rolling deploy the old pods keep creating organizations without a pin, after migration 0161 already ran.
The post-deploy task ``pin-organization-referrals-1669`` runs this pass automatically after the rollout. Use the
command to run it again by hand (dry-run first), after the last old web container stopped. Organizations that
changed owner (#1668) are skipped: their current owner's referral is not the right pin. Prints counts only.
"""

import typing as t

from django.core.management.base import BaseCommand, CommandParser
from django.db import transaction

from accounts.models import Referral
from events.models import Organization
from events.utils.referral_pin import pin_unpinned_to_owner_referral


class Command(BaseCommand):
    """Pin unpinned organizations to their owner's referral."""

    help = "Set Organization.referral from the owner's referral where it is not set (reruns the post-deploy task)."

    def add_arguments(self, parser: CommandParser) -> None:
        """Register ``--dry-run``."""
        parser.add_argument("--dry-run", action="store_true", help="Report the count without writing.")

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Run (or count) the pin pass."""
        dry_run: bool = options["dry_run"]
        # One predicate for both modes: a dry run runs the UPDATE and rolls it back.
        with transaction.atomic():
            count = pin_unpinned_to_owner_referral(Organization, Referral, exclude_transferred=True)
            if dry_run:
                transaction.set_rollback(True)
        verb = "Would pin" if dry_run else "Pinned"
        self.stdout.write(self.style.SUCCESS(f"{verb} {count} organization(s) to their owner's referral."))
