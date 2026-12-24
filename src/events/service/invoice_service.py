"""Platform fee invoice generation service.

Aggregates payment data, generates PDF invoices via WeasyPrint,
and handles invoice numbering and delivery.
"""

import typing as t
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

import structlog
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q, QuerySet, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from common.models import SiteSettings
from common.service.invoice_utils import (
    format_currency as format_currency,
)
from common.service.invoice_utils import (
    get_next_sequential_number,
    render_pdf,
)
from events.models.invoice import PlatformFeeCreditNote, PlatformFeeInvoice, PlatformFeeRecord
from events.models.organization import Organization
from events.models.subscription import MembershipPayment
from events.models.ticket import Payment

logger = structlog.get_logger(__name__)


class CombinedAggregate(t.TypedDict):
    """Ticket + membership platform fees merged for a single organization x currency."""

    currency: str
    fee_gross: Decimal
    fee_net: Decimal
    fee_vat: Decimal
    ticket_count: int
    ticket_revenue: Decimal
    ticket_fee_net: Decimal
    subscription_count: int
    subscription_revenue: Decimal
    subscription_fee_net: Decimal
    # Fee rows by (reverse charge, VAT rate); zero-fee rows do not count.
    vat_counts: Counter[tuple[bool, Decimal | None]]


def _get_next_invoice_number(year: int) -> str:
    """Generate the next sequential invoice number (e.g., RVL-2026-000001).

    Must be called inside ``transaction.atomic()``.
    """
    return get_next_sequential_number(PlatformFeeInvoice, "RVL-", year, "invoice_number")


def _get_next_credit_note_number(year: int) -> str:
    """Generate the next sequential credit note number (e.g., RVL-CN-2026-000001).

    Must be called inside ``transaction.atomic()``.
    """
    return get_next_sequential_number(PlatformFeeCreditNote, "RVL-CN-", year, "credit_note_number")


def _period_bounds(period_start: date, period_end: date) -> tuple[datetime, datetime]:
    """Half-open ``[start, end)`` aware datetimes for an inclusive date period."""
    return (
        timezone.make_aware(datetime.combine(period_start, time.min)),
        timezone.make_aware(datetime.combine(period_end + timedelta(days=1), time.min)),
    )


def _fee_sources(period_start: date, period_end: date) -> list[QuerySet[t.Any]]:
    """The fee rows that a period bills: the live payments and the records of removed payments.

    Each row has ``fee_org_id`` and ``is_ticket`` (False: a membership payment). Read the sources with
    :func:`_read_together`, never one by one.

    SUCCEEDED rows and REFUNDED rows count, because a refund does not return the fee. A
    REFUNDED ticket row counts only with a Stripe payment intent, which is stored when Stripe confirms the
    payment: staff can also mark a ticket refunded that was never paid online. A membership row counts only
    with a fee: OFFLINE / staff-recorded rows carry none, so they must not reach the counts, the revenue or the
    VAT treatment. A row without an organization does not count.
    """
    start, end = _period_bounds(period_start, period_end)
    live = {"created_at__gte": start, "created_at__lt": end}
    records = PlatformFeeRecord.objects.annotate(fee_org_id=F("organization_id")).filter(
        paid_at__gte=start, paid_at__lt=end
    )
    # The three status enums share these values.
    succeeded, refunded = Q(status=PlatformFeeRecord.Status.SUCCEEDED), Q(status=PlatformFeeRecord.Status.REFUNDED)
    ticket = succeeded | (refunded & Q(stripe_payment_intent_id__gt=""))
    membership = (succeeded | refunded) & Q(platform_fee__gt=0)
    sources: list[tuple[bool, QuerySet[t.Any]]] = [
        (True, Payment.objects.annotate(fee_org_id=F("ticket__event__organization_id")).filter(ticket, **live)),
        (
            False,
            MembershipPayment.objects.annotate(fee_org_id=F("subscription__organization_id")).filter(
                membership, **live
            ),
        ),
        (True, records.filter(ticket, source=PlatformFeeRecord.Source.TICKET)),
        (False, records.filter(membership, source=PlatformFeeRecord.Source.MEMBERSHIP)),
    ]
    return [
        rows.filter(fee_org_id__isnull=False).annotate(is_ticket=Value(is_ticket)).order_by()
        for is_ticket, rows in sources
    ]


def _read_together(queries: list[QuerySet[t.Any]]) -> QuerySet[t.Any]:
    """The rows of ``queries`` from one SQL statement, so from one snapshot.

    An account deletion moves a payment into a record. Between two statements, the same fee could be read twice.
    """
    return queries[0].union(*queries[1:], all=True)


def _recompute_fee_net_split(invoice: PlatformFeeInvoice) -> tuple[Decimal, Decimal]:
    """Re-derive an issued invoice's ``(ticket, membership)`` net-fee split.

    The split is not stored on the invoice, so the PDF-recovery path — which
    only has the persisted row — recomputes it from the same fee rows the
    original run aggregated (org x currency x period), applying the same
    ``platform_fee_net`` → ``platform_fee`` fallback so pre-VAT rows still land
    on their own line.

    The recomputed pair is then rescaled onto the invoice's *persisted*
    ``fee_net``, so the two line rows always add up to the subtotal printed
    right below them no matter what the rows now say.

    # ponytail: the rows can legitimately no longer sum to the issued
    # subtotal — a payment of the period can complete, or be removed, after
    # issuance — so a raw recompute would regenerate a filed PDF whose lines do
    # not reconcile with its own total. Apportioning the persisted subtotal
    # keeps the document internally consistent at the cost of an approximate
    # split (only on regeneration; the issue-time render is exact). Storing
    # the two components on ``PlatformFeeInvoice`` (a migration) is the
    # upgrade path.
    """
    org_id = t.cast(UUID, invoice.organization_id)
    net = Coalesce("platform_fee_net", "platform_fee")
    totals = {True: Decimal("0.00"), False: Decimal("0.00")}  # keyed by is_ticket
    sums = [
        rows.filter(fee_org_id=org_id, currency=invoice.currency, platform_fee__gt=0)
        .values("is_ticket")
        .annotate(total=Sum(net))
        for rows in _fee_sources(invoice.period_start, invoice.period_end)
    ]
    for row in _read_together(sums):
        totals[row["is_ticket"]] += row["total"] or Decimal("0.00")  # an empty source gives one NULL row
    ticket_net, membership_net = totals[True], totals[False]

    recomputed = ticket_net + membership_net
    if recomputed != invoice.fee_net:
        # Weight by the recomputed amounts; if every contributing payment has
        # since vanished from the live query, fall back to the stored counts.
        ticket_weight, weight_total = (
            (ticket_net, recomputed)
            if recomputed > 0
            else (Decimal(invoice.total_tickets), Decimal(invoice.total_tickets + invoice.total_subscription_payments))
        )
        ticket_net = (
            (invoice.fee_net * ticket_weight / weight_total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if weight_total > 0
            else invoice.fee_net
        )
        membership_net = invoice.fee_net - ticket_net
    return ticket_net, membership_net


def render_invoice_pdf(
    invoice: PlatformFeeInvoice,
    *,
    ticket_fee_net: Decimal | None = None,
    membership_fee_net: Decimal | None = None,
) -> bytes:
    """Render an invoice as a PDF using WeasyPrint.

    ``ticket_fee_net`` / ``membership_fee_net`` split the invoice's ``fee_net``
    across its two billed sources so each PDF line's amount matches its own
    quantity. Callers that still hold the generation aggregates pass them in;
    omitting them recomputes the split from the period's payments.
    """
    if ticket_fee_net is None or membership_fee_net is None:
        ticket_fee_net, membership_fee_net = _recompute_fee_net_split(invoice)
    return render_pdf(
        "invoices/platform_fee_invoice.html",
        {
            "platform_business_name": invoice.platform_business_name,
            "platform_business_address": invoice.platform_business_address,
            "platform_vat_id": invoice.platform_vat_id,
            "invoice_number": invoice.invoice_number,
            "issued_date": invoice.issued_at.strftime("%Y-%m-%d") if invoice.issued_at else "",
            "period_start": invoice.period_start.isoformat(),
            "period_end": invoice.period_end.isoformat(),
            "period_label": invoice.period_start.strftime("%B %Y"),
            "currency": invoice.currency,
            "org_name": invoice.org_name,
            "org_address": invoice.org_address,
            "org_vat_id": invoice.org_vat_id,
            "fee_gross": invoice.fee_gross,
            "fee_net": invoice.fee_net,
            "fee_vat": invoice.fee_vat,
            "fee_vat_rate": invoice.fee_vat_rate,
            "reverse_charge": invoice.reverse_charge,
            "total_tickets": invoice.total_tickets,
            "total_ticket_revenue": invoice.total_ticket_revenue,
            "ticket_fee_net": ticket_fee_net,
            "total_subscription_payments": invoice.total_subscription_payments,
            "total_subscription_revenue": invoice.total_subscription_revenue,
            "membership_fee_net": membership_fee_net,
        },
    )


def ensure_invoice_pdf_exists(invoice: PlatformFeeInvoice) -> None:
    """Regenerate the invoice PDF if it's missing.

    The PDF is saved outside the creation transaction (WeasyPrint is slow), so a
    worker crash can leave an ISSUED invoice without one. The recovery sweep calls
    this before re-sending so a lost document self-heals (issue #616).
    """
    if invoice.pdf_file:
        return
    pdf_bytes = render_invoice_pdf(invoice)
    invoice.pdf_file.save(f"{invoice.invoice_number}.pdf", ContentFile(pdf_bytes), save=False)
    invoice.save(update_fields=["pdf_file", "updated_at"])  # not a full-row write of a possibly stale instance


def get_invoice_recipients(org: Organization) -> list[str]:
    """Get the list of email recipients for an invoice.

    Returns:
        List of email addresses: org owner + billing_email (or contact_email fallback).
    """
    recipients: list[str] = []

    # Owner email
    if org.owner.email:
        recipients.append(org.owner.email)

    # Billing email, falling back to the contact email only when it is verified
    billing_email = org.billing_email or (org.contact_email if org.contact_email_verified else "")
    if billing_email and billing_email not in recipients:
        recipients.append(billing_email)

    return recipients


def _create_org_invoice(
    *,
    org: Organization,
    agg: CombinedAggregate,
    period_start: date,
    period_end: date,
    site: SiteSettings,
    year: int,
    now: datetime,
) -> PlatformFeeInvoice | None:
    """Create a single platform fee invoice for an organization + currency.

    Returns the created invoice, or None if it already exists or was skipped.
    """
    org_id = org.id
    currency = agg["currency"]

    fee_gross = agg["fee_gross"]
    fee_net = agg["fee_net"]
    fee_vat = agg["fee_vat"]

    fee_vat_rate, reverse_charge = _determine_vat_rate_and_reverse_charge(agg["vat_counts"])

    try:
        with transaction.atomic():
            # Idempotency check inside transaction to prevent race conditions.
            if PlatformFeeInvoice.objects.filter(
                organization_id=org_id,
                period_start=period_start,
                currency=currency,
            ).exists():
                logger.info("invoice_already_exists", org_id=str(org_id), period=str(period_start), currency=currency)
                return None

            invoice_number = _get_next_invoice_number(year)

            invoice = PlatformFeeInvoice.objects.create(
                organization=org,
                invoice_number=invoice_number,
                period_start=period_start,
                period_end=period_end,
                fee_gross=fee_gross,
                fee_net=fee_net,
                fee_vat=fee_vat,
                fee_vat_rate=fee_vat_rate,
                currency=currency,
                reverse_charge=reverse_charge,
                # Organization snapshot
                org_name=org.billing_name or org.name,
                org_vat_id=org.vat_id,
                org_vat_country=org.vat_country_code,
                org_address=org.billing_address_text(),
                # Platform snapshot
                platform_business_name=site.platform_business_name,
                platform_business_address=site.platform_business_address,
                platform_vat_id=site.platform_vat_id,
                # Aggregate stats
                total_tickets=agg["ticket_count"],
                total_ticket_revenue=agg["ticket_revenue"],
                total_subscription_payments=agg["subscription_count"],
                total_subscription_revenue=agg["subscription_revenue"],
                # Status
                status=PlatformFeeInvoice.InvoiceStatus.ISSUED,
                issued_at=now,
            )
    except IntegrityError:
        logger.info("invoice_duplicate_skipped", org_id=str(org_id), period=str(period_start), currency=currency)
        return None

    # Generate and attach PDF outside transaction (WeasyPrint is slow)
    pdf_bytes = render_invoice_pdf(
        invoice,
        ticket_fee_net=agg["ticket_fee_net"],
        membership_fee_net=agg["subscription_fee_net"],
    )
    invoice.pdf_file.save(
        f"{invoice_number}.pdf",
        ContentFile(pdf_bytes),
        save=True,
    )

    logger.info(
        "invoice_generated",
        invoice_number=invoice_number,
        org_id=str(org_id),
        fee_gross=str(fee_gross),
        currency=currency,
    )
    return invoice


def generate_invoices_for_period(
    period_start: date,
    period_end: date,
) -> list[PlatformFeeInvoice]:
    """Generate platform fee invoices for all organizations for a given period.

    Aggregates from Payment and MembershipPayment records (which snapshot the VAT
    rate at purchase time), and from the PlatformFeeRecord rows of removed
    payments. Creates one invoice per organization x currency combination,
    covering both fee kinds.
    Skips organizations with no collected fee in the period.

    Counts individual ticket payments (one per ticket) for the total_tickets stat.

    Args:
        period_start: First day of the period (inclusive).
        period_end: Last day of the period (inclusive).

    Returns:
        List of created PlatformFeeInvoice records.
    """
    site = SiteSettings.get_solo()
    now = timezone.now()
    year = period_start.year

    sources = _fee_sources(period_start, period_end)

    # One group per source x organization x currency x VAT treatment, merged below so an org billed on
    # several sources gets one invoice per currency.
    groups = list(
        _read_together(
            [
                rows.values(
                    "is_ticket",
                    "fee_org_id",
                    "currency",
                    "platform_fee_reverse_charge",
                    "platform_fee_vat_rate",
                ).annotate(
                    total_platform_fee=Sum("platform_fee"),
                    total_platform_fee_net=Sum(Coalesce("platform_fee_net", "platform_fee")),
                    total_platform_fee_vat=Sum("platform_fee_vat"),
                    total_amount=Sum("amount"),
                    row_count=Count("id"),
                    fee_row_count=Count("id", filter=Q(platform_fee__gt=0)),
                )
                for rows in sources
            ]
        )
    )
    # Tickets (or memberships) count for an organization x currency only when they carry a fee
    # in total. Zero-fee ticket rows then still count in the ticket stats.
    fee_bearing = {
        (group["is_ticket"], group["fee_org_id"], group["currency"])
        for group in groups
        if group["total_platform_fee"] > 0
    }

    combined: dict[tuple[UUID, str], CombinedAggregate] = {}

    def _slot(org_id: UUID, currency: str) -> CombinedAggregate:
        return combined.setdefault(
            (org_id, currency),
            CombinedAggregate(
                currency=currency,
                fee_gross=Decimal("0.00"),
                fee_net=Decimal("0.00"),
                fee_vat=Decimal("0.00"),
                ticket_count=0,
                ticket_revenue=Decimal("0.00"),
                ticket_fee_net=Decimal("0.00"),
                subscription_count=0,
                subscription_revenue=Decimal("0.00"),
                subscription_fee_net=Decimal("0.00"),
                vat_counts=Counter(),
            ),
        )

    for group in groups:
        if (group["is_ticket"], group["fee_org_id"], group["currency"]) not in fee_bearing:
            continue
        slot = _slot(group["fee_org_id"], group["currency"])
        gross = group["total_platform_fee"] or Decimal("0.00")
        slot["fee_gross"] += gross
        # A pre-VAT row has no net: its own gross counts (``Coalesce`` in the query, per row).
        net = group["total_platform_fee_net"] or Decimal("0.00")
        slot["fee_net"] += net
        slot["fee_vat"] += group["total_platform_fee_vat"] or Decimal("0.00")
        if group["fee_row_count"]:
            vat_treatment = (group["platform_fee_reverse_charge"], group["platform_fee_vat_rate"])
            slot["vat_counts"][vat_treatment] += group["fee_row_count"]
        revenue = group["total_amount"] or Decimal("0.00")
        # Kept per kind as well as summed: the invoice PDF bills tickets and
        # memberships on separate lines, so each line's amount must match its own
        # quantity (issue: a subscription-only org read "Tickets: 0 | 14.20").
        if group["is_ticket"]:
            slot["ticket_count"] += group["row_count"]
            slot["ticket_revenue"] += revenue
            slot["ticket_fee_net"] += net
        else:
            slot["subscription_count"] += group["row_count"]
            slot["subscription_revenue"] += revenue
            slot["subscription_fee_net"] += net

    # Prefetch all orgs that have payments to avoid N+1 queries in the loop
    org_ids = {org_id for org_id, _ in combined}
    orgs_by_id = {org.id: org for org in Organization.objects.select_related("owner").filter(id__in=org_ids)}

    created_invoices: list[PlatformFeeInvoice] = []

    for (org_id, _currency), combined_agg in combined.items():
        org = orgs_by_id.get(org_id)
        if not org:
            logger.warning("org_not_found_for_invoice", org_id=str(org_id))
            continue

        invoice = _create_org_invoice(
            org=org,
            agg=combined_agg,
            period_start=period_start,
            period_end=period_end,
            site=site,
            year=year,
            now=now,
        )
        if invoice:
            created_invoices.append(invoice)

    return created_invoices


def _determine_vat_rate_and_reverse_charge(
    vat_counts: Counter[tuple[bool, Decimal | None]],
) -> tuple[Decimal, bool]:
    """Determine VAT rate and reverse charge from the fee rows of an invoice.

    ``vat_counts`` holds the number of rows with a fee for each (reverse charge, VAT rate) that the rows
    stored. Ticket payments, membership payments and fee records are pooled into a single decision.
    Only marks as reverse charge if ALL payments in the period used it
    (a mix means the org's status changed mid-period — use normal VAT).

    The VAT rate is the dominant rate (most common across payments).
    This is informational on the invoice; actual fee_vat is the precise sum
    of individually-calculated payment amounts, so mid-month rate changes
    are handled correctly in the totals even if the displayed rate is approximate.

    Returns:
        Tuple of (fee_vat_rate, reverse_charge).
    """
    total = 0
    rc_count = 0
    rate_counts: Counter[Decimal] = Counter()  # non-RC rows only
    for (is_reverse_charge, rate), count in vat_counts.items():
        total += count
        if is_reverse_charge:
            rc_count += count
        elif rate is not None:
            rate_counts[rate] += count

    # Only mark as reverse charge if ALL payments used it
    if total > 0 and rc_count == total:
        return Decimal("0.00"), True

    if not rate_counts:
        # Fallback for pre-VAT payments
        return Decimal("0.00"), False

    return rate_counts.most_common(1)[0][0], False


def generate_monthly_invoices() -> list[PlatformFeeInvoice]:
    """Generate invoices for the previous month.

    Intended to be called on the 1st of each month.
    """
    today = timezone.localdate()
    # Previous month
    first_of_current = today.replace(day=1)
    last_of_previous = first_of_current - timedelta(days=1)
    first_of_previous = last_of_previous.replace(day=1)

    return generate_invoices_for_period(first_of_previous, last_of_previous)
