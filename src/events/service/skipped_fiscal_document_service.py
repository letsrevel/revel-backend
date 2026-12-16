"""Skipped fiscal documents: recording, listing, resolving (#1091) and the daily digest (#1073).

A row is written whenever a country policy makes Revel skip an attendee invoice or
credit note (see :mod:`events.models.skipped_fiscal_document`). The generation code in
:mod:`events.service.attendee_invoice_service` decides *when*; this module only
snapshots and stores, so it must not import that module (it imports this one).
"""

import typing as t
from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from common.models import SiteSettings
from common.utils import get_or_create_with_race_protection
from events.compliance import Decision
from events.models import (
    AttendeeInvoice,
    Event,
    Organization,
    OrganizationStaff,
    Payment,
    Refund,
    SkippedFiscalDocument,
    Ticket,
)
from events.models.attendee_invoice import InvoiceLineItemDict, vat_breakdown_of
from notifications.context_schemas import FiscalDocumentSkippedContext, SkippedFiscalDocumentItem
from notifications.enums import NotificationType

if t.TYPE_CHECKING:
    from accounts.models import RevelUser


class _Totals(t.TypedDict):
    total_gross: Decimal
    total_net: Decimal
    total_vat: Decimal


def _totals(line_items: list[InvoiceLineItemDict]) -> _Totals:
    """Header totals summed from the line items, so they always match ``vat_breakdown``."""
    buckets = vat_breakdown_of(line_items)
    zero = Decimal("0.00")
    return _Totals(
        total_gross=sum((b["gross_amount"] for b in buckets), zero),
        total_net=sum((b["net_amount"] for b in buckets), zero),
        total_vat=sum((b["vat_amount"] for b in buckets), zero),
    )


def _decision_fields(decision: Decision) -> dict[str, str]:
    return {
        "reason_code": SkippedFiscalDocument.ReasonCode(decision.code),
        "policy_country": decision.country,
        "reason": decision.reason,
    }


def record_skipped_invoice(
    payments: list[Payment], line_items: list[InvoiceLineItemDict], decision: Decision
) -> SkippedFiscalDocument:
    """Record the attendee invoice a policy refused for one checkout session; idempotent per session.

    Args:
        payments: The session's succeeded payments, with ``ticket__event__organization`` selected.
        line_items: The lines the invoice would have carried.
        decision: The refusal (with ``code`` and ``country``).

    Returns:
        The new record, or the one already stored for the session.
    """
    first = payments[0]
    snapshot: t.Mapping[str, t.Any] = first.buyer_billing_snapshot or {}
    defaults: dict[str, t.Any] = {
        "kind": SkippedFiscalDocument.Kind.INVOICE,
        **_decision_fields(decision),
        "organization": first.ticket.event.organization,
        "event": first.ticket.event,
        "user": first.user,
        "stripe_session_id": first.stripe_session_id,
        "buyer_name": snapshot.get("billing_name", ""),
        "buyer_email": snapshot.get("billing_email", ""),
        "buyer_vat_id": snapshot.get("vat_id", ""),
        "buyer_vat_country": snapshot.get("vat_country_code", ""),
        "buyer_address": snapshot.get("billing_address", ""),
        "buyer_vat_id_status": snapshot.get("vat_id_status", ""),
        "currency": first.currency,
        "line_items": line_items,
        **_totals(line_items),
    }
    with transaction.atomic():
        doc, created = get_or_create_with_race_protection(
            SkippedFiscalDocument,
            Q(stripe_session_id=first.stripe_session_id, kind=SkippedFiscalDocument.Kind.INVOICE),
            defaults,
        )
        if created:
            doc.payments.set(payments)
    return doc


def record_skipped_credit_note(
    *,
    source: AttendeeInvoice | SkippedFiscalDocument,
    decision: Decision,
    line_items: list[InvoiceLineItemDict],
    payments: t.Collection[Payment],
    refunds: list[Refund] | None,
) -> SkippedFiscalDocument:
    """Record a credit note a policy refused, for refunds not covered by an earlier record.

    The caller filters out refunds already credited or recorded, under a lock on ``source``.

    Args:
        source: The Revel invoice the credit note would correct, or the skipped invoice record.
        decision: The refusal (with ``code`` and ``country``).
        line_items: The lines the credit note would have carried.
        payments: The refunded payments it covers.
        refunds: The refund rows it covers; ``None`` on the legacy payment-keyed path.
    """
    doc = SkippedFiscalDocument.objects.create(
        kind=SkippedFiscalDocument.Kind.CREDIT_NOTE,
        **_decision_fields(decision),
        organization=source.organization,
        event=source.event,
        user=source.user,
        stripe_session_id=source.stripe_session_id,
        invoice=source if isinstance(source, AttendeeInvoice) else None,
        parent=source if isinstance(source, SkippedFiscalDocument) else None,
        buyer_name=source.buyer_name,
        buyer_email=source.buyer_email,
        buyer_vat_id=source.buyer_vat_id,
        buyer_vat_country=source.buyer_vat_country,
        buyer_address=source.buyer_address,
        buyer_vat_id_status=getattr(source, "buyer_vat_id_status", ""),
        currency=source.currency,
        line_items=line_items,
        **_totals(line_items),
    )
    doc.payments.set(payments)
    if refunds:
        doc.refunds.set(refunds)
    return doc


def _skipped_invoices() -> QuerySet[SkippedFiscalDocument]:
    return SkippedFiscalDocument.objects.filter(kind=SkippedFiscalDocument.Kind.INVOICE)


def invoice_skipped_annotation() -> Exists:
    """Per ticket: whether its sale's attendee invoice was skipped. Annotate as ``invoice_skipped``."""
    return Exists(_skipped_invoices().filter(payments__ticket_id=OuterRef("pk")))


def ticket_invoice_skipped(ticket: Ticket) -> bool:
    """Whether the ticket's attendee invoice was skipped; reads the annotation when present."""
    annotated: bool | None = getattr(ticket, "invoice_skipped", None)
    if annotated is not None:
        return annotated
    return _skipped_invoices().filter(payments__ticket_id=ticket.pk).exists()


def list_skipped_documents(organization: Organization) -> QuerySet[SkippedFiscalDocument]:
    """The organization's skipped documents, newest first, with what the list schema reads."""
    return (
        SkippedFiscalDocument.objects.filter(organization=organization)
        .select_related("event", "invoice")
        .prefetch_related("payments")
        .order_by("-decided_at", "-id")
    )


def resolve_skipped_document(
    doc: SkippedFiscalDocument, user: "RevelUser", external_reference: str
) -> SkippedFiscalDocument:
    """Mark a skipped document as issued in the organizer's own system (re-resolving updates the reference)."""
    doc.resolved_at = timezone.now()
    doc.resolved_by = user
    doc.external_reference = external_reference
    doc.save(update_fields=["resolved_at", "resolved_by", "external_reference", "updated_at"])
    return doc


# ---------------------------------------------------------------------------
# Daily digest to the organizer (#1073)
# ---------------------------------------------------------------------------

# ponytail: the digest lists the most recent documents only; the link opens the full list.
_DIGEST_ITEMS = 10


def notify_skipped_documents() -> int:
    """Send each organization one digest of the documents skipped since its last one.

    For the daily beat task. Rows with ``notified_at`` unset are claimed under a row
    lock (``skip_locked``, so an overlapping run skips them), notified and stamped in
    the same transaction, and the notifications' dispatch waits for the commit
    (``notification_requested`` uses ``on_commit``). An exception raised here rolls the
    stamp back; one inside the notification handler is logged and swallowed by it, like
    for every other type. Rows are stamped even when every recipient muted the type, so
    re-enabling it does not replay old digests. Rows whose organization is gone are never
    notified.

    Returns:
        The number of organizations notified.
    """
    org_ids = list(
        SkippedFiscalDocument.objects.filter(notified_at__isnull=True, organization__isnull=False)
        .values_list("organization_id", flat=True)
        .distinct()
    )
    notified = 0
    for org_id in org_ids:
        with transaction.atomic():
            # Lock the organization row so an ownership transfer cannot commit between the owner
            # and the staff reads of the digest (#1913). Organization before documents, the order
            # an organization delete uses; NO KEY UPDATE does not block FK inserts.
            organization = Organization.objects.select_for_update(no_key=True).filter(pk=org_id).first()
            if organization is None:  # Deleted since the id list was read.
                continue
            docs = list(
                SkippedFiscalDocument.objects.select_for_update(skip_locked=True, of=("self",))
                .select_related("event")
                .filter(organization_id=org_id, notified_at__isnull=True)
                .order_by("-decided_at", "-id")
            )
            if not docs:
                continue
            _send_digest(organization, docs)
            SkippedFiscalDocument.objects.filter(pk__in=[doc.pk for doc in docs]).update(notified_at=timezone.now())
        notified += 1
    return notified


def _send_digest(organization: Organization, docs: list[SkippedFiscalDocument]) -> None:
    """Notify the owner (all documents, linked to the skipped list) and ``manage_tickets`` staff.

    Each staff member gets only the documents of the events where their effective permission
    allows it (an event override over the default map, #1913), linked to the tickets. Staff who
    may see the same documents share one context.
    """
    from notifications.service.eligibility import NOTIFICATION_REQUIRED_PERMISSIONS
    from notifications.service.notification_helpers import notify_org_staff

    base = SiteSettings.get_solo().frontend_base_url
    admin = f"{base}/org/{organization.slug}/admin"
    permission = NOTIFICATION_REQUIRED_PERMISSIONS[NotificationType.FISCAL_DOCUMENT_SKIPPED]
    payment_events = _payment_events(docs)
    # Staff need the permission on the payments' events AND the stored event, so a label that falls
    # back to the stored event always names an event the recipient holds.
    covered = {doc.pk: payment_events[doc.pk] | ({doc.event_id} if doc.event_id else set()) for doc in docs}
    # A document whose payments are all on one event other than its stored one is shown under that event.
    single = {pk: next(iter(ids)) for pk, ids in payment_events.items() if len(ids) == 1}
    names = dict(Event.objects.filter(id__in=set(single.values())).values_list("id", "name"))
    labels = {pk: (event_id, names.get(event_id, "")) for pk, event_id in single.items()}

    def context(subset: list[SkippedFiscalDocument], is_owner: bool) -> FiscalDocumentSkippedContext:
        items = [_digest_item(doc, admin, labels.get(doc.pk)) for doc in subset[:_DIGEST_ITEMS]]
        gross: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
        for doc in subset:
            gross[doc.kind][doc.currency] += doc.total_gross
        invoices = sum(doc.kind == SkippedFiscalDocument.Kind.INVOICE for doc in subset)

        def totals(kind: str) -> list[str]:
            return [f"{currency} {amount:.2f}" for currency, amount in sorted(gross[kind].items())]

        return FiscalDocumentSkippedContext(
            organization_id=str(organization.id),
            organization_name=organization.name,
            document_count=len(subset),
            invoice_count=invoices,
            credit_note_count=len(subset) - invoices,
            invoice_totals=totals(SkippedFiscalDocument.Kind.INVOICE),
            credit_note_totals=totals(SkippedFiscalDocument.Kind.CREDIT_NOTE),
            items=items,
            more_count=len(subset) - len(items),
            is_owner=is_owner,
            action_url=f"{admin}/billing/skipped-documents" if is_owner else items[0]["tickets_url"],
        )

    owner = organization.owner
    groups = _staff_document_groups(organization, docs, permission, covered)
    audiences = [([owner], context(docs, True))]
    audiences += [(users, context([docs[index] for index in allowed], False)) for allowed, users in groups.items()]
    for group, ctx in audiences:
        notify_org_staff(
            organization_id=organization.id,
            notification_type=NotificationType.FISCAL_DOCUMENT_SKIPPED,
            context=ctx,
            sender=notify_skipped_documents,
            recipients=group,
        )


def _payment_events(docs: list[SkippedFiscalDocument]) -> dict[t.Any, set[UUID]]:
    """The events of each document's payments (#1913).

    A series-pass document spans several events, and a credit note covers only its refunded
    payments, while ``event`` holds one event copied from the source's first payment.
    """
    # ponytail: read from the live payments; a deleted paid ticket takes its Payment (and its event) with
    # it. Upgrade: snapshot the covered event ids when the document is recorded (#1924).
    events: dict[t.Any, set[UUID]] = defaultdict(set)
    for doc_pk, event_id in SkippedFiscalDocument.objects.filter(pk__in=[doc.pk for doc in docs]).values_list(
        "pk", "payments__ticket__event_id"
    ):
        if event_id is not None:
            events[doc_pk].add(event_id)
    return events


def _staff_document_groups(
    organization: Organization,
    docs: list[SkippedFiscalDocument],
    permission: str,
    covered: dict[t.Any, set[UUID]],
) -> dict[tuple[int, ...], list["RevelUser"]]:
    """Group the non-owner staff by the indexes of the documents they may see (#1913).

    A staff member needs the permission on every event a document covers (its payments' events
    and its stored event). A document with no event left follows the default map.
    """

    def may_see(row: OrganizationStaff, doc: SkippedFiscalDocument) -> bool:
        if not covered[doc.pk]:
            return row.has_permission(permission)
        return all(row.has_permission(permission, str(event_id)) for event_id in covered[doc.pk])

    groups: dict[tuple[int, ...], list[RevelUser]] = defaultdict(list)
    staff_rows = OrganizationStaff.objects.filter(organization=organization).select_related(
        "user__notification_preferences"
    )
    for row in staff_rows:
        if row.user_id == organization.owner_id:
            continue
        allowed = tuple(index for index, doc in enumerate(docs) if may_see(row, doc))
        if allowed:
            groups[allowed].append(row.user)
    return groups


def _digest_item(
    doc: SkippedFiscalDocument, admin_url: str, event: tuple[UUID, str] | None = None
) -> SkippedFiscalDocumentItem:
    """One digest line; invoices link to the event's tickets filtered on ``invoice_skipped``.

    ``event`` is the one event the document covers when it differs from the stored one (a credit
    note for one event of a series-pass invoice, #1913); otherwise the stored event is shown.
    """
    event_id, event_name = event or (doc.event_id, doc.event.name if doc.event else "")
    if event_id is None:
        tickets_url = f"{admin_url}/events"
    else:
        tickets_url = f"{admin_url}/events/{event_id}/tickets"
        if doc.kind == SkippedFiscalDocument.Kind.INVOICE:
            tickets_url += "?invoice_skipped=true"
    return SkippedFiscalDocumentItem(
        kind=doc.kind,
        event_name=event_name,
        buyer_name=doc.buyer_name,
        buyer_vat_id=doc.buyer_vat_id,
        amount=f"{doc.currency} {doc.total_gross:.2f}",
        policy_country=doc.policy_country,
        tickets_url=tickets_url,
    )
