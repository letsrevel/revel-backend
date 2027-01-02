"""The sales file does not change when the clean-up removes the kept tickets of an erased account (#2100)."""

import typing as t
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from accounts.models import RevelUser
from accounts.tasks.gdpr import delete_user_account
from events.models import (
    Dispute,
    Event,
    Organization,
    Payment,
    PlatformFeeRecord,
    Refund,
    SaleRecordRefund,
    Ticket,
    TicketTier,
)
from events.models.attendee_invoice import AttendeeInvoice, AttendeeInvoiceCreditNote
from events.service import kept_holdings_cleanup
from events.service.attendee_invoice_service import generate_attendee_invoice
from events.tests.test_account_erasure.conftest import make_payment, make_ticket
from events.tests.test_account_erasure.test_refund_after_deletion import (
    _ACCOUNT,
    _SECRET,
    _issue_refund,
    _post_webhook,
    _settled,
    connected_organization,
)
from events.tests.test_account_erasure.test_sale_records import (
    Method,
    Status,
    _at,
    _online,
    _output,
    _refund,
    _ticket,
    _ticket_totals,
    holder,
    org,
)
from events.tests.test_attendee_invoice._helpers import (
    MOCK_RENDER_PDF,
    MOCK_SEND_EMAIL,
    _create_payment,
    _default_billing_snapshot,
    _make_org_invoicing_ready,
)

__all__ = ["connected_organization", "holder", "org"]  # fixtures of the sibling modules

pytestmark = pytest.mark.django_db

Factory = t.Callable[[timedelta], Event]

_NAMES = ("buyer@example.com", "Ada", "Lovelace")


@pytest.fixture(autouse=True)
def outside_services(settings: t.Any, tmp_path: t.Any) -> t.Iterator[None]:
    """Fake Stripe, PDF rendering and email; keep the files of the test in its own folder."""
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STRIPE_WEBHOOK_SECRETS = [_SECRET]
    with (
        patch("common.service.invoice_utils.HTML") as html,
        patch(MOCK_RENDER_PDF, return_value=b"%PDF-1.4"),
        patch(MOCK_SEND_EMAIL),
        patch("stripe.checkout.Session.expire"),
    ):
        html.return_value.write_pdf.return_value = b"%PDF-1.4"
        yield


def _erase(user: RevelUser) -> None:
    """Delete the account through the real path. The account keeps its holdings."""
    delete_user_account(str(user.pk))
    assert RevelUser.objects.filter(pk=user.pk, erased_at__isnull=False).exists()


def _age(*events: Event) -> None:
    """Move the events past the 120 days."""
    end = timezone.now() - timedelta(days=200)
    Event.objects.filter(pk__in=[e.pk for e in events]).update(start=end - timedelta(hours=2), end=end)


def _clean_up() -> kept_holdings_cleanup.CleanupResult:
    with TestCase.captureOnCommitCallbacks(execute=True):
        result = kept_holdings_cleanup.remove_due_kept_holdings(timezone.now())
    assert result.failed == 0
    return result


# ---- revenue, VAT, reports and records ----


class Built(t.NamedTuple):
    """The id of the expected sale record, the totals of the year, and a change that follows the erasure."""

    record_id: t.Any
    gross: str
    refunds: str = "0.00"
    after_erasure: t.Callable[[], object] = lambda: None


def _online_sale(user: RevelUser, event: Event) -> Built:
    ticket = _ticket(user, event, price="41.17", guest_name="Ada Lovelace")
    payment = _online(user, event, "37.13", net_amount=Decimal("32.86"), vat_amount=Decimal("4.27"), vat_rate=13)
    Ticket.objects.filter(pk=ticket.pk).delete()  # only the sale with the stored VAT stays
    return Built(payment.pk, "37.13")


def _offline_sale(user: RevelUser, event: Event) -> Built:
    ticket = _ticket(user, event, method=Method.OFFLINE, price="59.31", guest_name="Ada Lovelace")
    return Built(ticket.pk, "59.31")


def _online_part_refund(user: RevelUser, event: Event) -> Built:
    payment = _online(user, event, "97.31")
    _refund(payment, "11.11", succeeded=_at(4))
    return Built(payment.pk, "97.31", "11.11")


def _offline_part_refund(user: RevelUser, event: Event) -> Built:
    ticket = _ticket(user, event, method=Method.OFFLINE, price="67.41")

    def _cancel() -> object:
        return Ticket.objects.filter(pk=ticket.pk).update(
            status=Status.CANCELLED, offline_refund_amount=Decimal("4.03"), cancelled_at=_at(5)
        )

    return Built(ticket.pk, "67.41", "4.03", _cancel)


@pytest.mark.parametrize("build", [_online_sale, _offline_sale, _online_part_refund, _offline_part_refund])
def test_the_clean_up_changes_no_revenue_view_and_records_only_the_removed_sale(
    org: Organization,
    holder: RevelUser,
    ended_event_factory: Factory,
    build: t.Callable[[RevelUser, Event], Built],
) -> None:
    old = ended_event_factory(-timedelta(days=5))
    later = ended_event_factory(-timedelta(days=30))
    sale = build(holder, old)
    stays = _online(holder, later, "109.13")
    _erase(holder)
    sale.after_erasure()
    _age(old)
    assert not PlatformFeeRecord.objects.exists()
    year = _output(org, [old, later])
    may = _output(org, [old, later], (_at(5, 1).date(), _at(5, 31).date()))
    assert _ticket_totals(year) == (Decimal(sale.gross) + Decimal("109.13"), Decimal(sale.refunds), 2)

    assert _clean_up().tickets == 1

    assert list(Payment.objects.values_list("pk", flat=True)) == [stays.pk]
    assert list(Ticket.objects.values_list("pk", flat=True)) == [stays.ticket_id]
    assert _output(org, [old, later]) == year
    assert _output(org, [old, later], (_at(5, 1).date(), _at(5, 31).date())) == may
    record = PlatformFeeRecord.objects.get()
    assert record.pk == sale.record_id
    stored = [str(PlatformFeeRecord.objects.values().get()), str(list(SaleRecordRefund.objects.values()))]
    for text in _NAMES:
        assert text not in "".join(stored)


def test_a_pending_refund_that_succeeds_after_the_clean_up_changes_the_record(
    holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization
) -> None:
    event = ended_event_factory(-timedelta(days=5))
    payment = make_payment(make_ticket(holder, event))
    _erase(holder)
    refund = _issue_refund(payment)
    _age(event)
    _clean_up()
    assert not Payment.objects.exists()
    assert not Refund.objects.exists()
    record = PlatformFeeRecord.objects.get()
    assert (record.refund_amount, record.refunds.get().status) == (None, Refund.RefundStatus.PENDING)

    _post_webhook("refund.updated", _settled(refund, "succeeded"), "evt_ok")

    record.refresh_from_db()
    assert (record.status, record.refund_amount) == (PlatformFeeRecord.Status.REFUNDED, Decimal("10.00"))
    row = record.refunds.get()
    assert (row.status, row.succeeded_at) == (Refund.RefundStatus.SUCCEEDED, record.refunded_at)
    assert row.succeeded_at is not None


def test_an_open_dispute_stays_as_it_was(holder: RevelUser, ended_event_factory: Factory) -> None:
    event = ended_event_factory(-timedelta(days=5))
    payment = make_payment(make_ticket(holder, event))
    _erase(holder)
    Dispute.objects.create(
        organization=event.organization,
        stripe_dispute_id="dp_open",
        stripe_payment_intent_id=str(payment.stripe_payment_intent_id),
        amount=Decimal("10.00"),
        currency="EUR",
        status=Dispute.DisputeStatus.NEEDS_RESPONSE,
    )
    before = Dispute.objects.values().get()
    _age(event)

    _clean_up()

    assert not Payment.objects.exists()
    assert Dispute.objects.values().get() == before


# ---- invoices and credit notes ----


class Purchase(t.NamedTuple):
    """One Stripe session with tickets of two events, and its issued invoice."""

    first: Payment
    second: Payment
    first_event: Event
    second_event: Event
    invoice: AttendeeInvoice


@pytest.fixture
def purchase(holder: RevelUser, ended_event_factory: Factory, connected_organization: Organization) -> Purchase:
    """Two payments of 100.00 on one invoice; then the account is erased."""
    organization = _make_org_invoicing_ready(connected_organization)
    organization.invoicing_mode = Organization.InvoicingMode.AUTO
    organization.stripe_account_id = _ACCOUNT
    organization.save()
    events = [ended_event_factory(-timedelta(days=days)) for days in (5, 30)]
    payments = []
    for index, event in enumerate(events):
        tier = TicketTier.objects.create(
            event=event, name="Pass tier", price=100, payment_method=TicketTier.PaymentMethod.ONLINE
        )
        payment = _create_payment(
            user=holder,
            event=event,
            tier=tier,
            session_id="cs_pass",
            buyer_billing_snapshot=_default_billing_snapshot(),
            guest_name=f"Guest {index}",
        )
        Payment.objects.filter(pk=payment.pk).update(stripe_payment_intent_id="pi_pass")
        payment.refresh_from_db()
        payments.append(payment)
    invoice = generate_attendee_invoice("cs_pass")
    assert invoice is not None and invoice.status == AttendeeInvoice.InvoiceStatus.ISSUED
    assert invoice.total_gross == Decimal("200.00")
    _erase(holder)
    return Purchase(payments[0], payments[1], events[0], events[1], invoice)


def _settle_full_refund(payment: Payment, stripe_id: str) -> None:
    """Refund ``payment`` as Revel does and let Stripe report success. The credit-note task runs."""
    from events.tasks import generate_attendee_credit_note_task

    with patch.object(generate_attendee_credit_note_task, "delay"):
        refund = _issue_refund(payment, stripe_id)
    _post_webhook("refund.updated", _settled(refund, "succeeded"), f"evt_{stripe_id}")


def _invoice_state() -> tuple[dict[str, t.Any], list[dict[str, t.Any]]]:
    """Every stored field of the invoice and its notes, without the link to the account and the write time."""
    invoice = t.cast("dict[str, t.Any]", AttendeeInvoice.objects.values().get())
    notes = t.cast("list[dict[str, t.Any]]", list(AttendeeInvoiceCreditNote.objects.order_by("pk").values()))
    for row in (invoice, *notes):
        del row["updated_at"]
    del invoice["user_id"]
    return invoice, notes


def test_an_issued_invoice_and_its_credit_note_stay_unchanged(purchase: Purchase) -> None:
    _settle_full_refund(purchase.first, "re_first")
    before = _invoice_state()
    assert len(before[1]) == 1
    assert before[0]["buyer_name"] == "Buyer GmbH"
    _age(purchase.first_event, purchase.second_event)

    _clean_up()

    assert not Payment.objects.exists()
    assert _invoice_state() == before


@pytest.mark.parametrize("already_credited", [True, False], ids=["removed_has_note", "removed_has_none"])
def test_a_later_refund_of_the_live_payment_makes_a_correct_credit_note(
    purchase: Purchase, already_credited: bool
) -> None:
    if already_credited:
        _settle_full_refund(purchase.first, "re_first")
    earlier = list(AttendeeInvoiceCreditNote.objects.values_list("pk", flat=True))
    assert len(earlier) == int(already_credited)
    _age(purchase.first_event)
    _clean_up()
    assert list(Payment.objects.values_list("pk", flat=True)) == [purchase.second.pk]

    _settle_full_refund(purchase.second, "re_second")

    note = AttendeeInvoiceCreditNote.objects.exclude(pk__in=earlier).get()
    assert note.amount_gross == Decimal("100.00")
    notes = AttendeeInvoiceCreditNote.objects.all()
    credited = tuple(sum(getattr(n, field) for n in notes) for field in ("amount_gross", "amount_net", "amount_vat"))
    purchase.invoice.refresh_from_db()
    if already_credited:  # the two notes reverse the whole invoice, to the cent
        invoice = purchase.invoice
        assert credited == (invoice.total_gross, invoice.total_net, invoice.total_vat)
    else:
        assert credited == (Decimal("100.00"), Decimal("81.97"), Decimal("18.03"))
    assert [line["payment_id"] for line in note.line_items] == [str(purchase.second.pk)]
    assert list(note.payments.values_list("pk", flat=True)) == [purchase.second.pk]
    expected = AttendeeInvoice.InvoiceStatus.CANCELLED if already_credited else AttendeeInvoice.InvoiceStatus.ISSUED
    assert purchase.invoice.status == expected
