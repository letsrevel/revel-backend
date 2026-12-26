# src/events/management/commands/bootstrap_events.py
"""Bootstrap comprehensive example data for events, organizations, and questionnaires.

This command creates a realistic dataset for frontend development and testing,
including multiple organizations, diverse events, users with various relationships,
tags, potluck items, questionnaires, and more.
"""

import typing as t

import structlog
from django.core.management.base import BaseCommand
from django.utils import timezone

from events.suppression import suppress_outbound_events

from .bootstrap_helpers import (
    BootstrapState,
    attach_cover_art,
    attach_org_logos,
    configure_organization_billing,
    configure_platform_billing,
    create_couples_event,
    create_dietary_data,
    create_event_series,
    create_events,
    create_follows,
    create_global_bans,
    create_organizations,
    create_payments_and_invoice,
    create_potluck_items,
    create_questionnaires,
    create_referral_payouts,
    create_tags,
    create_ticket_tiers,
    create_user_relationships,
    create_users,
    create_venues,
    open_default_tiers,
)

logger = structlog.get_logger(__name__)


class Command(BaseCommand):
    """Bootstrap comprehensive example data for events, organizations, and questionnaires.

    This command creates a realistic dataset for frontend development and testing,
    including multiple organizations, diverse events, users with various relationships,
    tags, potluck items, questionnaires, and more.
    """

    help = "Bootstrap comprehensive example data for events, organizations, and questionnaires."

    @suppress_outbound_events()  # seed data must not notify an operator webhook destination
    def handle(self, *args: t.Any, **options: t.Any) -> None:  # pragma: no cover
        """Bootstrap example data."""
        logger.info("Starting bootstrap process...")
        started = timezone.now()

        state = BootstrapState()

        # Load cities
        state.load_cities()

        # Create tags
        create_tags(state)

        # Create users
        create_users(state)

        # Seed global bans (banned email + domain) for the registration-blocked E2E journey
        create_global_bans()

        # Create organizations
        create_organizations(state)

        # Create venues
        create_venues(state)

        # Create event series
        create_event_series(state)

        # Create events
        create_events(state)

        # Attach bundled cover art to orgs and events (cached in storage, no upload pipeline)
        attach_cover_art(state)

        # Draw placeholder logos for the orgs so the frontend's branding accents render
        attach_org_logos(state)

        # Create ticket tiers
        create_ticket_tiers(state)

        # A couples' event with group ticket tiers and one group ticket (#1770)
        create_couples_event(state)

        # Create potluck items
        create_potluck_items(state)

        # Create user relationships
        create_user_relationships(state)

        # Create follow relationships
        create_follows(state)

        # Create dietary data
        create_dietary_data(state)

        # Create questionnaires
        create_questionnaires(state)

        # Configure platform billing (SiteSettings)
        configure_platform_billing()

        # Configure organization billing (VAT IDs, billing addresses)
        configure_organization_billing(state)

        # Create payments and generate a sample invoice with PDF
        create_payments_and_invoice(state)

        # Create referral payouts with real PDF statements (B2B Gutschrift + B2C payout statement)
        create_referral_payouts(state)

        open_default_tiers(started)

        logger.info("Bootstrap complete! See README.md in this directory for details.")
