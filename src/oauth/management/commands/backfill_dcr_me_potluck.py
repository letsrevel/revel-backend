"""Re-run the ``oauth`` 0004 retarget after a rollout (#1911).

During a rolling deploy, old containers keep registering DCR clients with the old scope list after migration 0004 ran.
Those clients miss ``me:potluck``. This command applies the same frozen-list retarget again: only DCR clients whose
``allowed_scopes`` is exactly the pre-change list gain the scope. Manual and narrowed apps are never touched, and a
second run changes nothing.
"""

import importlib
import typing as t

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import transaction

_MIGRATION = importlib.import_module("oauth.migrations.0004_dcr_allowed_scopes_me_potluck")


class Command(BaseCommand):
    help = "Give me:potluck to DCR clients that still hold the untouched pre-#1911 scope seed. Safe to re-run."

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Run the migration's forward step in one transaction (its read locks the rows it may change)."""
        with transaction.atomic():
            _MIGRATION.add_me_potluck(apps, None)
        self.stdout.write("Done: untouched DCR seeds hold me:potluck.")
