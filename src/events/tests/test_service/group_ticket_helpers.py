"""Shared builders for the group ticket lifecycle tests (#1770): real checkout, then the webhook for online."""

import typing as t
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from accounts.models import RevelUser
from events.models import Event, Organization, Payment, Ticket, TicketTier
from events.schema import TicketPurchaseItem
from events.service.batch_ticket_service import BatchTicketService
from events.service.stripe_webhooks import StripeEventHandler
from events.tests.test_series_pass.test_backfill import _completed_checkout_event

PRICE = Decimal("40.00")
POLICY = {"tiers": [{"hours_before_event": 24, "refund_percentage": 50}], "flat_fee": "0"}


def make_event(organization: Organization) -> Event:
    """An open event, a week away, with a stripe-ready organization, no event cap and an open check-in window."""
    organization.stripe_account_id = "acct_group"
    organization.stripe_charges_enabled = True
    organization.stripe_details_submitted = True
    organization.vat_country_code = "AT"
    organization.vat_rate = Decimal("20.00")
    organization.save()
    now = timezone.now()
    return Event.objects.create(
        organization=organization,
        name="Group Event",
        slug="group-event",
        event_type=Event.EventType.PUBLIC,
        start=now + timedelta(days=7),
        status=Event.EventStatus.OPEN,
        visibility=Event.Visibility.PUBLIC,
        max_tickets_per_user=None,
        require_ticket_names=False,
        can_attend_without_login=True,
        check_in_starts_at=now - timedelta(hours=1),
        check_in_ends_at=now + timedelta(days=8),
    )


def make_tier(event: Event, method: TicketTier.PaymentMethod, size: int = 3, **kw: t.Any) -> TicketTier:
    """A group tier that lets the buyer cancel with a 50% refund until a day before the event."""
    defaults: dict[str, t.Any] = {
        "name": f"Group {method} {size}",
        "price": PRICE,
        "currency": "EUR",
        "payment_method": method,
        "people_per_ticket": size,
        "total_quantity": 90,
        "allow_user_cancellation": True,
        "refund_policy": POLICY,
    }
    defaults.update(kw)
    return TicketTier.objects.create(event=event, **defaults)


def buy_group(event: Event, tier: TicketTier, user: RevelUser, pwyc_amount: Decimal | None = None) -> list[Ticket]:
    """Buy one group through the real checkout. An online group is paid by the real session webhook."""
    size = tier.people_per_ticket
    items = [TicketPurchaseItem(guest_name=f"P{i}") for i in range(size)]
    result = BatchTicketService(event, tier, user).create_batch(items=items, pwyc_amount=pwyc_amount)
    if isinstance(result, tuple):
        tickets, reservation_id = result
        Payment.objects.filter(reservation_id=reservation_id).update(stripe_session_id="cs_group_1")
        webhook = _completed_checkout_event("cs_group_1")
        StripeEventHandler(webhook).handle_checkout_session_completed(webhook)
        return list(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).order_by("created_at", "pk"))
    assert isinstance(result, list)
    return result


def lead_and_companions(tickets: list[Ticket]) -> tuple[Ticket, list[Ticket]]:
    """Split a bought group by ``group_id``: the lead is the ticket whose id is the group id."""
    lead = next(tk for tk in tickets if tk.pk == tk.group_id)
    return lead, [tk for tk in tickets if tk.pk != lead.pk]


def statuses(tickets: list[Ticket]) -> set[str]:
    """The distinct committed statuses of the tickets."""
    return set(Ticket.objects.filter(pk__in=[tk.pk for tk in tickets]).values_list("status", flat=True))
