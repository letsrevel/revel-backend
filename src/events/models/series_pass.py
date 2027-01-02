import typing as t

from django.conf import settings
from django.contrib.gis.db import models
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MinValueValidator
from django.utils.translation import gettext_lazy as _

from common.fields import MarkdownField, ProtectedFileField
from common.models import TimeStampedModel
from events.utils.coverage_lock import lock_row
from events.utils.purchase_rules import tier_rule_stricter_than_pass
from events.utils.series_pass_coverage import event_coverage_error
from events.utils.tier_pricing import ONLINE_MINIMUM

from .event_series import EventSeries
from .mixins import VisibilityMixin
from .ticket import TicketTier

if t.TYPE_CHECKING:
    from .event import Event


class SeriesPass(TimeStampedModel, VisibilityMixin):
    """A season-ticket product on an EventSeries.

    Covers the events mapped via SeriesPassTierLink. Price decreases by
    ``pro_rata_discount`` for each covered event that has already started or is CANCELLED.
    """

    event_series = models.ForeignKey(EventSeries, on_delete=models.CASCADE, related_name="series_passes")
    name = models.CharField(max_length=255, db_index=True)
    visibility = models.CharField(
        choices=VisibilityMixin.Visibility.choices,
        default=VisibilityMixin.Visibility.PUBLIC,
        max_length=20,
        db_index=True,
    )
    description = MarkdownField(null=True, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    pro_rata_discount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default=settings.DEFAULT_CURRENCY)
    payment_method = models.CharField(
        choices=TicketTier.PaymentMethod.choices,
        default=TicketTier.PaymentMethod.ONLINE,
        max_length=20,
        db_index=True,
    )
    purchasable_by = models.CharField(
        choices=TicketTier.PurchasableBy.choices,
        default=TicketTier.PurchasableBy.PUBLIC,
        max_length=20,
        db_index=True,
    )
    sales_start_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sales_end_at = models.DateTimeField(null=True, blank=True, db_index=True)
    is_active = models.BooleanField(default=True)
    total_quantity = models.PositiveIntegerField(default=None, null=True, blank=True)
    quantity_sold = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["event_series", "name"], name="unique_series_pass_name"),
        ]
        ordering = ["event_series", "name"]

    def __str__(self) -> str:
        return f"{self.name} for series {self.event_series.name}"

    def covered_tier_links(self) -> "models.QuerySet[SeriesPassTierLink]":
        """The links of the events this pass covers: a CANCELLED event is not covered (#1494)."""
        from .event import Event

        return self.tier_links.exclude(event__status=Event.EventStatus.CANCELLED)

    def _validate_sales_window(self, old: t.Mapping[str, t.Any] | None) -> None:
        """Refuse a sales end at or before the sales start; only for a new row or a changed window field."""
        if old is not None and (
            self.sales_start_at == old["sales_start_at"] and self.sales_end_at == old["sales_end_at"]
        ):
            return
        if self.sales_start_at and self.sales_end_at and self.sales_end_at <= self.sales_start_at:
            raise DjangoValidationError({"sales_end_at": _("Pass sales end time must be after the sales start time.")})

    def _validate_free_price(self, old: t.Mapping[str, t.Any] | None) -> None:
        """Refuse a FREE pass with a price; only for a new row or a changed price or payment method."""
        if old is not None and self.price == old["price"] and self.payment_method == old["payment_method"]:
            return
        if self.payment_method == TicketTier.PaymentMethod.FREE and self.price is not None and self.price > 0:
            raise DjangoValidationError({"price": _("A free pass cannot have a price.")})

    def _validate_online_minimum(self, old: t.Mapping[str, t.Any] | None) -> None:
        """Refuse an ONLINE pass below the online minimum; only for a new row or a changed price or method (#1629)."""
        if old is not None and self.price == old["price"] and self.payment_method == old["payment_method"]:
            return
        if (
            self.payment_method == TicketTier.PaymentMethod.ONLINE
            and self.price is not None
            and self.price < ONLINE_MINIMUM
        ):
            raise DjangoValidationError(
                {"price": str(_("Minimum price for ONLINE payments is {}.")).format(ONLINE_MINIMUM)}
            )

    def clean(self) -> None:
        """Reject unsupported payment methods, inconsistent purchasable_by values, and unsafe field changes."""
        super().clean()
        if self.payment_method == TicketTier.PaymentMethod.AT_THE_DOOR:
            raise DjangoValidationError(
                {"payment_method": _("At-the-door payment is not supported for series passes.")}
            )
        if self.purchasable_by in (
            TicketTier.PurchasableBy.INVITED,
            TicketTier.PurchasableBy.INVITED_AND_MEMBERS,
        ):
            raise DjangoValidationError({"purchasable_by": _("Series passes cannot be invitation-restricted.")})
        if (
            self.purchasable_by == TicketTier.PurchasableBy.NON_MEMBERS
            and self.visibility == self.Visibility.MEMBERS_ONLY
        ):
            raise DjangoValidationError(
                {"purchasable_by": _("A pass for non-members only cannot be visible to members only.")}
            )
        old = (
            None
            if self._state.adding
            else SeriesPass.objects.filter(pk=self.pk)
            .values("currency", "payment_method", "purchasable_by", "price", "sales_start_at", "sales_end_at")
            .first()
        )
        self._validate_sales_window(old)
        self._validate_free_price(old)
        self._validate_online_minimum(old)
        if old is not None:
            if self.currency != old["currency"]:
                self._assert_currency_change_allowed()
            # Only when the rule changes, so existing mismatched links do not block unrelated edits.
            # Reads the links as stored: an admin submit that also deletes the offending inline row still fails
            # here (inline deletes run after the parent saves); saving twice works around it.
            if self.purchasable_by != old["purchasable_by"]:
                lock_row(SeriesPass, self.pk)  # a concurrent add_tier_links waits, or this waits for it (#1618)
                links = self.tier_links.select_related("tier").prefetch_related("tier__restricted_to_membership_tiers")
                if any(
                    tier_rule_stricter_than_pass(
                        link.tier.purchasable_by,
                        self.purchasable_by,
                        tier_restricted_to_membership_tiers=bool(link.tier.restricted_to_membership_tiers.all()),
                    )
                    for link in links
                ):
                    raise DjangoValidationError(
                        {
                            "purchasable_by": _(
                                "A covered tier has a stricter purchase rule; change the tier or unlink it first."
                            )
                        }
                    )
            # Held passes were purchased (and their tickets materialized) under
            # the original payment semantics; switching mid-flight would corrupt
            # confirmation/refund flows for existing holders.
            if self.payment_method != old["payment_method"] and (
                self.held_passes.exclude(status=HeldSeriesPass.HeldSeriesPassStatus.CANCELLED).exists()
            ):
                raise DjangoValidationError(
                    {"payment_method": _("Payment method cannot be changed while the pass has holders.")}
                )

    def _assert_currency_change_allowed(self) -> None:
        """Tier links are validated against the pass currency at link time; a later change would break that.

        It first locks the pass row, as ``add_tier_links`` does, so a new link and this change cannot both pass (#1618).
        """
        lock_row(SeriesPass, self.pk)
        if self.tier_links.exists():
            raise DjangoValidationError({"currency": _("Currency cannot be changed once the pass covers events.")})


class SeriesPassTierLink(TimeStampedModel):
    """Maps a SeriesPass to one existing tier per covered event."""

    series_pass = models.ForeignKey(SeriesPass, on_delete=models.CASCADE, related_name="tier_links")
    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="series_pass_links")
    tier = models.ForeignKey(TicketTier, on_delete=models.CASCADE, related_name="series_pass_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["series_pass", "event"], name="unique_series_pass_event"),
        ]

    def __str__(self) -> str:
        return f"{self.series_pass_id} -> {self.event_id} ({self.tier_id})"

    def clean(self) -> None:
        """Validate the tier/event/series/currency/seating consistency contract."""
        super().clean()
        try:
            if self.tier.event_id != self.event_id:
                raise DjangoValidationError({"tier": _("Tier must belong to the covered event.")})
            if self.event.event_series_id != self.series_pass.event_series_id:
                raise DjangoValidationError({"event": _("Event must belong to the pass's series.")})
            if self.tier.currency != self.series_pass.currency:
                raise DjangoValidationError({"tier": _("Tier currency must match the pass currency.")})
            if self.tier.seat_assignment_mode != TicketTier.SeatAssignmentMode.NONE:
                raise DjangoValidationError({"tier": _("Assigned-seating tiers cannot back a series pass.")})
            if self.tier.people_per_ticket > 1:
                raise DjangoValidationError({"tier": _("Group tickets cannot back a series pass.")})
            if self.tier.price_type == TicketTier.PriceType.PWYC:
                # A pass has one fixed price; PWYC per-ticket price semantics don't
                # compose with materialized pass tickets (nothing is paid per ticket).
                raise DjangoValidationError({"tier": _("Pay What You Can tiers cannot back a series pass.")})
            # Only new links or a changed tier/pass/event: a link that predates #1332 or #1617 must stay re-saveable
            # (admin inlines re-clean every row), so existing mismatched links are left as they are.
            stored = (
                SeriesPassTierLink.objects.filter(pk=self.pk)
                .values_list("tier_id", "series_pass_id", "event_id")
                .first()
            )
            # A stored row that is gone (deleted meanwhile) counts as new: a save then INSERTs the link again.
            link_changed = self._state.adding or stored != (self.tier_id, self.series_pass_id, self.event_id)
            # The coverage gate of the API (``validate_events_coverable``), also for the Django admin (#1617).
            if link_changed and (error := event_coverage_error(self.series_pass.event_series, self.event)):
                raise DjangoValidationError({"event": error})
            if link_changed and tier_rule_stricter_than_pass(
                self.tier.purchasable_by,
                self.series_pass.purchasable_by,
                tier_restricted_to_membership_tiers=self.tier.restricted_to_membership_tiers.exists(),
            ):
                raise DjangoValidationError(
                    {"tier": _("This tier's purchase rule is stricter than the pass's, so the pass cannot cover it.")}
                )
        except ObjectDoesNotExist:
            # A nonexistent tier/event/series id: clean_fields() (run by full_clean()
            # just before clean()) already recorded the FK-existence check as a
            # ValidationError, so return and let full_clean() report that as a clean
            # 400 instead of this dereference escaping as an unhandled 500.
            return


class HeldSeriesPass(TimeStampedModel):
    """A user's purchased series pass. Its id is the QR payload (``series:<uuid>``)."""

    QR_PREFIX: t.ClassVar[str] = "series:"

    class HeldSeriesPassStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        ACTIVE = "active", "Active"
        CANCELLED = "cancelled", "Cancelled"

    series_pass = models.ForeignKey(SeriesPass, on_delete=models.PROTECT, related_name="held_passes")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="held_series_passes")
    status = models.CharField(
        max_length=20, choices=HeldSeriesPassStatus.choices, default=HeldSeriesPassStatus.PENDING, db_index=True
    )
    price_paid = models.DecimalField(max_digits=10, decimal_places=2)
    stripe_session_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    # Holder snapshot, written only when the account is erased (it then has no name or real email).
    holder_name = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    # Not an EmailField: a stored snapshot must never fail full_clean on save (as MembershipRecord.email).
    holder_email = models.CharField(max_length=254, blank=True, default="", db_default="", editable=False)
    # End of the last covered event that is over, for an erased account: the event and its link can be deleted later.
    last_covered_end = models.DateTimeField(null=True, blank=True, editable=False)
    attribution = models.JSONField(
        null=True,
        blank=True,
        help_text="Campaign tags the pass was bought through (#922); copied onto every ticket "
        "materialised for it, including later backfills and series extensions.",
    )

    pdf_file = ProtectedFileField(upload_to="series_passes/pdf/", null=True, blank=True)
    pkpass_file = ProtectedFileField(upload_to="series_passes/pkpass/", null=True, blank=True)
    file_content_hash = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["series_pass", "user"],
                condition=~models.Q(status="cancelled"),
                name="unique_active_held_pass_per_user",
            ),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"HeldSeriesPass {self.id} ({self.user_id})"

    @property
    def qr_payload(self) -> str:
        """QR/barcode payload for this held pass.

        Check-in contract: ``check_in_service.resolve_check_in_ticket_id`` strips
        ``QR_PREFIX`` back off a scanned code to resolve the held pass id, so this
        is the single source of truth every generator (PDF, Apple Wallet, Google Wallet) must use.
        """
        return f"{self.QR_PREFIX}{self.id}"


def assert_event_change_keeps_coverage(event: "Event", exclude: t.Collection[str] = ()) -> None:
    """Refuse a change that takes a covered event outside the series pass coverage gate (#1598, #1600).

    The gate (``validate_events_coverable``) accepts only PUBLIC, ticketed events of the pass's series, so a covered
    event may not later become private or members-only, move out of its series, or stop requiring a ticket (#1600).
    A status change is not refused: a pass purchase refuses a covered event that is not OPEN. Any link counts, also
    of an inactive pass. The check compares with the stored row: an event that already broke the rule before the
    check stays saveable for other edits.

    A field in ``exclude`` is not checked: a save that does not write it, a field that is not on the form, or a
    deferred field (``TimeStampedModel.save`` excludes those; ``clean_fields`` loads every other one first). The
    stored row is read only when a checked field is present, and the links only when a checked field changes.
    A change first locks the event row, as ``add_tier_links`` does, so a link and a change cannot both pass (#1618).
    """
    if event._state.adding:
        return
    pairs = (("event_type", "event_type"), ("event_series", "event_series_id"), ("requires_ticket", "requires_ticket"))
    fields = [attname for name, attname in pairs if name not in exclude]
    stored = type(event)._base_manager.filter(pk=event.pk).values(*fields).first() if fields else None
    if stored is None:
        return
    errors: dict[str, t.Any] = {}
    public = event.EventType.PUBLIC
    if "event_type" in stored and stored["event_type"] == public and event.event_type != public:
        errors["event_type"] = _("A series pass covers this event, so it must stay public.")
    if "event_series_id" in stored and stored["event_series_id"] != event.event_series_id:
        errors["event_series"] = _("A series pass covers this event, so it must stay in its series.")
    if "requires_ticket" in stored and stored["requires_ticket"] and not event.requires_ticket:
        errors["requires_ticket"] = _("A series pass covers this event, so it must keep requiring a ticket.")
    if not errors:
        return
    lock_row(type(event), event.pk)  # a concurrent add_tier_links waits, or this waits for it and sees its link (#1618)
    if SeriesPassTierLink.objects.filter(event_id=event.pk).exists():
        raise DjangoValidationError(errors)
