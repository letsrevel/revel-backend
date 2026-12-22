# src/events/management/commands/bootstrap_demo_personas.py
"""Seed one demo organization per sales persona.

Additive and idempotent by skipping: a persona whose organization slug already exists is
left alone. It creates its own organizations and ``@example.com`` accounts only. Dates
are relative to today, so they roll forward with the regular demo reset.
"""

import typing as t

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from events import models as events_models
from events.suppression import suppress_outbound_events

from .demo_persona_helpers import PERSONAS, owner_email
from .demo_video_helpers import DEMO_PASSWORD


class Command(BaseCommand):
    """Seed the persona organizations and print their owner accounts."""

    help = "Seed one demo organization per sales persona (DEMO_MODE only; skips existing ones)."

    def handle(self, *args: t.Any, **options: t.Any) -> None:
        """Seed each missing persona in its own transaction.

        Raises:
            CommandError: If DEMO_MODE is not enabled.
        """
        # PUBLIC organizations owned by accounts with a published password: never in production.
        if not settings.DEMO_MODE:
            raise CommandError(
                "This command can only be run when DEMO_MODE=True. "
                "Set DEMO_MODE=True in your environment to seed the demo personas."
            )

        self.stdout.write(self.style.MIGRATE_HEADING(f"Demo personas (password: {DEMO_PASSWORD})"))
        for persona in PERSONAS:
            if events_models.Organization.objects.filter(slug=persona.org_slug).exists():
                state = "skipped, exists"
            else:
                # Outside the transaction, so that events emitted by its commit callbacks are suppressed too.
                with suppress_outbound_events(), transaction.atomic():
                    persona.seed()
                state = "seeded"
            self.stdout.write(f"  {owner_email(persona.key):<32} /org/{persona.org_slug} ({state})")
