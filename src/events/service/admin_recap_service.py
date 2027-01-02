"""Platform-activity recap for the operator (#1680).

It feeds the webhooks operator summary (``webhooks.service.summaries``): the builder counts what was created
in a window (the previous local day by default) and the formatter renders it as plain text.

Lives in ``events`` because it aggregates across ``accounts`` and ``events`` models, and
``common`` must never import from apps.
"""

import datetime
from dataclasses import dataclass, field

from django.db.models import Count, Q

from accounts.models import RevelUser
from events.models import Event, EventRSVP, Organization, Ticket
from events.service.collected_money import PaymentTotals as PaymentTotals
from events.service.collected_money import membership_payment_totals, ticket_payment_totals
from events.service.platform_revenue_service import FeeTotals, local_midnight, platform_fee_totals

MAX_ORG_NAMES = 10
MAX_ORG_NAME_LEN = 40
MAX_MESSAGE_LEN = 1024  # Pushover's limit; Discord's 2000 is implied


@dataclass(frozen=True)
class DailyRecap:
    """Counts of what was created in ``[start, end)``."""

    start: datetime.datetime
    end: datetime.datetime
    registered_users: int
    guest_users: int
    organization_names: list[str]
    events: int
    tickets: int
    rsvps: int
    payments: PaymentTotals
    membership_payments: PaymentTotals
    fees: dict[str, FeeTotals] = field(default_factory=dict)


def previous_local_day_window(now: datetime.datetime | None = None) -> tuple[datetime.datetime, datetime.datetime]:
    """Return ``[yesterday 00:00, today 00:00)`` in the current time zone (Europe/Vienna) as aware datetimes."""
    return local_midnight(now, days_back=1), local_midnight(now)


def build_daily_recap(
    now: datetime.datetime | None = None,
    *,
    start: datetime.datetime | None = None,
    end: datetime.datetime | None = None,
) -> DailyRecap:
    """Count what was created in ``[start, end)``, or during the previous local calendar day.

    Pass both ``start`` and ``end`` for a custom window (for example, a weekly summary). Otherwise the window
    is the previous local day relative to ``now``.

    "Collected" payments are the SUCCEEDED or REFUNDED payments, with their full amounts. The payments that an
    account deletion removed count too, and the rows are those of the revenue report
    (:mod:`events.service.collected_money`): ticket payments only while their tier is ONLINE. The fee totals have
    their own rule (:func:`platform_fee_totals`). Ticket payments are bucketed by ``created_at`` (``Payment``
    has no paid timestamp; checkout creates it and it succeeds minutes later, while ``updated_at`` moves on
    refund). Membership payments use ``occurred_at``, falling back to ``created_at``.
    """
    if start is None or end is None:
        start, end = previous_local_day_window(now)
    window = {"created_at__gte": start, "created_at__lt": end}
    user_counts = RevelUser.objects.filter(date_joined__gte=start, date_joined__lt=end).aggregate(
        guests=Count("pk", filter=Q(guest=True)),
        registered=Count("pk", filter=Q(guest=False)),
    )
    return DailyRecap(
        start=start,
        end=end,
        registered_users=user_counts["registered"],
        guest_users=user_counts["guests"],
        organization_names=list(
            Organization.objects.filter(**window).order_by("created_at").values_list("name", flat=True)
        ),
        events=Event.objects.filter(**window).count(),
        tickets=Ticket.objects.filter(**window).count(),
        rsvps=EventRSVP.objects.filter(**window).count(),
        payments=ticket_payment_totals(start, end),
        membership_payments=membership_payment_totals(start, end),
        fees=platform_fee_totals(start, end),
    )


def _money(totals: PaymentTotals) -> str:
    return ", ".join(f"{currency} {amount:.2f}" for currency, amount in totals.by_currency.items()) or "none"


def _fees(fees: dict[str, FeeTotals]) -> str:
    return (
        "; ".join(
            f"{f.currency} {f.net:.2f} net + {f.vat:.2f} VAT (set aside) = {f.gross:.2f} gross" for f in fees.values()
        )
        or "none"
    )


def _org_line(names: list[str], fixed_len: int) -> str:
    """Org count plus as many (truncated) names as fit in ``MAX_MESSAGE_LEN`` next to ``fixed_len`` other chars."""
    clipped = [n if len(n) <= MAX_ORG_NAME_LEN else n[:MAX_ORG_NAME_LEN] + "…" for n in names]
    for shown in range(min(len(clipped), MAX_ORG_NAMES), -1, -1):
        line = f"Orgs: {len(names)}"
        if shown:
            more = f" and {len(names) - shown} more" if shown < len(names) else ""
            line += f" ({', '.join(clipped[:shown])}{more})"
        if fixed_len + len(line) + 1 <= MAX_MESSAGE_LEN:
            return line
    return f"Orgs: {len(names)}"


def is_empty(recap: DailyRecap) -> bool:
    """Return True when nothing happened in the window (all counts zero, no names, payments or fees)."""
    return not (
        recap.registered_users
        or recap.guest_users
        or recap.organization_names
        or recap.events
        or recap.tickets
        or recap.rsvps
        or recap.payments.count
        or recap.membership_payments.count
        or recap.fees
    )


def format_daily_recap(recap: DailyRecap, label: str = "daily") -> str:
    """Render the recap as a compact plain-text message of at most ``MAX_MESSAGE_LEN`` characters.

    Args:
        recap: The recap to render.
        label: The cadence word in the first line (``daily`` or ``weekly``).
    """
    head = [
        f"Revel {label} recap — {recap.start:%a %d %b %Y}",
        f"Users: {recap.registered_users} registered, {recap.guest_users} guests",
    ]
    tail = [
        f"Events: {recap.events} · Tickets: {recap.tickets} · RSVPs: {recap.rsvps}",
        f"Payments collected: {recap.payments.count} ({_money(recap.payments)})",
        f"Membership payments collected: {recap.membership_payments.count} ({_money(recap.membership_payments)})",
        f"Fees: {_fees(recap.fees)}",
    ]
    fixed_len = sum(len(line) + 1 for line in [*head, *tail])
    message = "\n".join([*head, _org_line(recap.organization_names, fixed_len), *tail])
    return message if len(message) <= MAX_MESSAGE_LEN else message[: MAX_MESSAGE_LEN - 1] + "…"
