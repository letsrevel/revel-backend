from django.core.validators import MinValueValidator
from django.db import models

from common.fields import ProtectedFileField
from common.models import EmailDeliverableMixin, TimeStampedModel

from .refund import Refund


class PlatformFeeInvoice(EmailDeliverableMixin, TimeStampedModel):
    """Monthly platform fee invoice for an organization.

    Snapshots org and platform details at generation time for historical accuracy,
    even if the organization is later deleted or changes details.
    """

    class InvoiceStatus(models.TextChoices):
        DRAFT = "draft"
        ISSUED = "issued"
        PAID = "paid"
        CANCELLED = "cancelled"

    organization = models.ForeignKey(
        "events.Organization",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="platform_fee_invoices",
    )
    invoice_number = models.CharField(
        max_length=30,
        unique=True,
        help_text="Sequential invoice number (e.g., RVL-2024-001234).",
    )
    period_start = models.DateField(help_text="First day of the invoiced period.")
    period_end = models.DateField(help_text="Last day of the invoiced period.")

    # Fee breakdown
    fee_gross = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)], help_text="Total fee (VAT-inclusive)."
    )
    fee_net = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)], help_text="Fee excluding VAT."
    )
    fee_vat = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)], help_text="VAT portion of the fee."
    )
    fee_vat_rate = models.DecimalField(max_digits=5, decimal_places=2, help_text="VAT rate applied to this invoice.")
    currency = models.CharField(max_length=3, default="EUR", help_text="ISO 4217 currency code.")
    reverse_charge = models.BooleanField(
        default=False, help_text="Whether reverse charge applies (EU B2B cross-border)."
    )

    # Organization snapshot
    org_name = models.CharField(max_length=255)
    org_vat_id = models.CharField(max_length=20, blank=True, default="")
    org_vat_country = models.CharField(max_length=2, blank=True, default="")
    org_address = models.TextField(blank=True, default="")

    # Platform snapshot
    platform_business_name = models.CharField(max_length=255)
    platform_business_address = models.TextField()
    platform_vat_id = models.CharField(max_length=20)

    # Aggregate stats
    total_tickets = models.PositiveIntegerField(default=0, help_text="Number of tickets sold in this period.")
    total_ticket_revenue = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, help_text="Total ticket revenue in this period."
    )
    total_subscription_payments = models.PositiveIntegerField(
        default=0, help_text="Number of membership subscription payments in this period."
    )
    total_subscription_revenue = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, help_text="Total membership subscription revenue in this period."
    )

    # Status & delivery
    status = models.CharField(max_length=20, choices=InvoiceStatus.choices, default=InvoiceStatus.DRAFT)
    issued_at = models.DateTimeField(null=True, blank=True, help_text="When the invoice was issued.")
    pdf_file = ProtectedFileField(upload_to="invoices/platform_fee/", null=True, blank=True)

    class Meta:
        ordering = ["-period_start", "org_name"]
        indexes = [
            models.Index(fields=["organization", "period_start"], name="idx_invoice_org_period"),
            models.Index(fields=["status"], name="idx_invoice_status"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "period_start", "currency"],
                name="unique_invoice_per_org_period_currency",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.invoice_number} ({self.org_name}, {self.period_start:%Y-%m})"


class PlatformFeeCreditNote(TimeStampedModel):
    """Credit note for refunds on already-invoiced platform fee payments."""

    invoice = models.ForeignKey(
        PlatformFeeInvoice,
        on_delete=models.PROTECT,
        related_name="credit_notes",
    )
    credit_note_number = models.CharField(
        max_length=30,
        unique=True,
        help_text="Sequential credit note number (e.g., RVL-CN-2024-001234).",
    )

    # Refunded fee breakdown
    fee_gross = models.DecimalField(max_digits=10, decimal_places=2, help_text="Refunded fee (VAT-inclusive).")
    fee_net = models.DecimalField(max_digits=10, decimal_places=2, help_text="Refunded fee excluding VAT.")
    fee_vat = models.DecimalField(max_digits=10, decimal_places=2, help_text="Refunded VAT portion.")

    issued_at = models.DateTimeField(null=True, blank=True, help_text="When the credit note was issued.")
    pdf_file = ProtectedFileField(upload_to="invoices/credit_notes/", null=True, blank=True)

    # Link to the refunded payment for traceability
    payment = models.ForeignKey(
        "events.Payment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="credit_notes",
        help_text="The refunded payment that triggered this credit note.",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.credit_note_number} (for {self.invoice.invoice_number})"


class PlatformFeeRecord(TimeStampedModel):
    """A sale that an account deletion removed: its platform fee, and what the organizer's revenue needs.

    The platform fee invoice, the referral payout and the operator fee totals count these rows with the
    payments. The revenue pages and the report count the rows that have ``sold_at``; while the ticket of
    another person still exists, the payment method of its tier decides instead. The ``id`` is the pk of the
    removed payment, or of the removed ticket for an offline sale. A record has no name, email address or user
    id. It keeps the reference to the payment and to the ticket, so Stripe or a kept attendee invoice can still
    link it to a person: treat it as personal data.
    """

    class Source(models.TextChoices):
        TICKET = "ticket"
        MEMBERSHIP = "membership"
        # Offline and at the door. It has no fee, so the fee readers must ignore it.
        OFFLINE_TICKET = "offline_ticket"

    class Status(models.TextChoices):
        SUCCEEDED = "succeeded"
        REFUNDED = "refunded"

    organization = models.ForeignKey(
        "events.Organization",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="platform_fee_records",
    )
    source = models.CharField(max_length=20, choices=Source.choices)
    status = models.CharField(max_length=20, choices=Status.choices)
    paid_at = models.DateTimeField(help_text="When the payment was created. The invoice period uses it.")

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3)
    platform_fee = models.DecimalField(max_digits=10, decimal_places=2)
    platform_fee_net = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    platform_fee_vat = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    platform_fee_vat_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    platform_fee_reverse_charge = models.BooleanField(default=False)

    refund_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    stripe_payment_intent_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    stripe_invoice_id = models.CharField(max_length=255, blank=True, default="")

    # The sale. Rows written before these columns existed hold the fee only.
    sold_at = models.DateTimeField(
        null=True, blank=True, help_text="The sale date of the revenue report. Empty: the row holds only a fee."
    )
    # No database constraint on these two links: the previous release does not know them, so its delete of an
    # event or a tier would fail on them. The insert also takes no lock on the event and the tier.
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sale_records",
        db_constraint=False,
    )
    tier = models.ForeignKey(
        "events.TicketTier",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sale_records",
        db_constraint=False,
    )
    event_end = models.DateTimeField(
        null=True, blank=True, help_text="End of the event at the deletion. Used when the event is gone."
    )
    item_name = models.CharField(
        max_length=255, blank=True, default="", db_default="", help_text="The event, or the membership plan."
    )
    tier_name = models.CharField(max_length=255, blank=True, default="", db_default="")
    ticket_id = models.UUIDField(null=True, blank=True, db_index=True, help_text="The id of the ticket. Not a link.")
    ticket_number = models.CharField(max_length=64, blank=True, default="", db_default="")
    stripe_session_id = models.CharField(max_length=255, blank=True, default="", db_default="")

    net_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    vat_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    reverse_charge = models.BooleanField(default=False, db_default=False)
    buyer_country = models.CharField(max_length=10, blank=True, default="", db_default="")
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "sale record"
        ordering = ["-paid_at"]
        indexes = [
            models.Index(fields=["organization", "paid_at"], name="idx_fee_record_org_paid"),
        ]

    def __str__(self) -> str:
        return f"Sale record {self.id} ({self.amount} {self.currency})"


class SaleRecordRefund(TimeStampedModel):
    """One refund of an online ticket sale in :class:`PlatformFeeRecord`.

    The ``id`` is the pk of the removed ``Refund``. A sale can have several refunds in different periods, so
    the revenue report needs each one with its date.
    """

    record = models.ForeignKey(PlatformFeeRecord, on_delete=models.CASCADE, related_name="refunds")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=20, choices=Refund.RefundStatus.choices)
    succeeded_at = models.DateTimeField(null=True, blank=True, help_text="The refund counts in this period.")
    stripe_refund_id = models.CharField(max_length=255, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"Refund {self.id} ({self.status}) of sale record {self.record_id}"
