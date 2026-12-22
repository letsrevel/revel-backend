# src/events/management/commands/demo_persona_helpers/card_payments.py
"""Move the one Stripe test account from org Alpha to the venue persona, for card payments on the demo (#1989).

Only ``reset_events --venue-card-payments`` calls it. ``bootstrap`` and a reset without the flag leave Alpha on
Stripe, which E2E runs and films need.
Every write is a ``QuerySet.update`` or a ``bulk_create``, so no signal fires: no Stripe call, no email, no webhook.
"""

from decimal import Decimal

import structlog
from django.conf import settings
from django.db import transaction

from events import models as events_models

from .base import PAYMENT_INSTRUCTIONS
from .stages import VENUE_SLUG

logger = structlog.get_logger(__name__)

ALPHA_SLUG = "revel-events-collective"
#: Fictional. No VAT ID on purpose: VIES validation must not see this organization.
_VENUE_BILLING = {
    "vat_country_code": "AT",
    "vat_rate": Decimal("20.00"),
    "billing_name": "Werk Halle Veranstaltungs GmbH (Demo)",
    "billing_address": "Industriezeile 89\n4020 Linz, Austria",
    "billing_address_line1": "Industriezeile 89",
    "billing_postal_code": "4020",
    "billing_city": "Linz",
    "billing_country_code": "AT",
}


def move_test_stripe_account() -> None:
    """Give the test account to the venue and turn its paid tiers and passes ONLINE; turn Alpha's OFFLINE.

    It changes nothing without ``CONNECTED_TEST_STRIPE_ID`` or when one of the two organizations is missing.
    """
    account = settings.CONNECTED_TEST_STRIPE_ID
    if not account:
        logger.info("demo_stripe_account_move_skipped", reason="CONNECTED_TEST_STRIPE_ID is unset")
        return
    organizations = {
        organization.slug: organization
        for organization in events_models.Organization.objects.filter(slug__in=[ALPHA_SLUG, VENUE_SLUG])
    }
    if len(organizations) < 2:
        logger.info("demo_stripe_account_move_skipped", reason="an organization is missing")
        return
    with transaction.atomic():
        # Alpha first: the account id is unique.
        _leave(organizations[ALPHA_SLUG])
        _join(organizations[VENUE_SLUG], account)
    logger.info("demo_stripe_account_moved", organization=VENUE_SLUG)


def _leave(organization: events_models.Organization) -> None:
    """Disconnect ``organization``; what it sold by card is now paid by bank transfer."""
    events_models.Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id=None, stripe_charges_enabled=False, stripe_details_submitted=False
    )
    methods = events_models.TicketTier.PaymentMethod
    events_models.TicketTier.objects.filter(event__organization=organization, payment_method=methods.ONLINE).update(
        payment_method=methods.OFFLINE, manual_payment_instructions=PAYMENT_INSTRUCTIONS
    )
    events_models.SeriesPass.objects.filter(
        event_series__organization=organization, payment_method=methods.ONLINE
    ).update(payment_method=methods.OFFLINE)
    plan_methods = events_models.MembershipSubscriptionPlan.PaymentMethod
    events_models.MembershipSubscriptionPlan.objects.filter(
        tier__organization=organization, payment_method=plan_methods.ONLINE
    ).update(payment_method=plan_methods.OFFLINE)


def _join(organization: events_models.Organization, account: str) -> None:
    """Connect ``organization``, sell its paid tiers and passes by card and record the seeded sales as card sales.

    Its membership plan stays OFFLINE: an ONLINE plan needs a Stripe product and price.
    """
    events_models.Organization.objects.filter(pk=organization.pk).update(
        stripe_account_id=account, stripe_charges_enabled=True, stripe_details_submitted=True, **_VENUE_BILLING
    )
    methods = events_models.TicketTier.PaymentMethod
    events_models.TicketTier.objects.filter(
        event__organization=organization, payment_method=methods.OFFLINE, price__gt=0
    ).update(payment_method=methods.ONLINE, manual_payment_instructions=None)
    # update() passes the "no method change with holders" rule; the payments below give the holders a card sale.
    events_models.SeriesPass.objects.filter(
        event_series__organization=organization, payment_method=methods.OFFLINE, price__gt=0
    ).update(payment_method=methods.ONLINE)
    _record_card_sales(organization)


def _record_card_sales(organization: events_models.Organization) -> None:
    """One SUCCEEDED ``Payment`` per sold ticket on an ONLINE tier, or the owner's revenue page shows nothing.

    No PaymentIntent, so no refund can reach Stripe (a refund request is refused). No platform fee, so no fee
    invoice comes from these rows.
    A pass ticket carries its share of the pass price in ``price_paid``, so the pass is counted once.
    """
    statuses = events_models.Ticket.TicketStatus
    tickets = events_models.Ticket.objects.select_related("tier").filter(
        event__organization=organization,
        tier__payment_method=events_models.TicketTier.PaymentMethod.ONLINE,
        status__in=[statuses.ACTIVE, statuses.CHECKED_IN],
        payment__isnull=True,
    )
    payments = []
    for ticket in tickets:
        session_id = f"demo_seed_{ticket.held_pass_id or ticket.pk}"
        payments.append(
            events_models.Payment(
                ticket=ticket,
                user_id=ticket.user_id,
                stripe_session_id=session_id,
                status=events_models.Payment.PaymentStatus.SUCCEEDED,
                amount=ticket.price_paid if ticket.price_paid is not None else ticket.tier.price,
                platform_fee=0,
                currency=ticket.tier.currency,
            )
        )
        if ticket.held_pass_id:
            events_models.HeldSeriesPass.objects.filter(pk=ticket.held_pass_id).update(stripe_session_id=session_id)
    events_models.Payment.objects.bulk_create(payments)
