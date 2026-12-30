"""A ticket that another person will use, for a day membership (#2072)."""

from django.conf import settings
from django.contrib.gis.db import models
from django.utils.translation import gettext_lazy as _

from common.models import TimeStampedModel

DAY_MEMBER_QR_PREFIX = "guest:"


class TicketDayMemberState(models.TextChoices):
    WAITING = "waiting", _("Waiting")
    # The ticket is cancelled: no code, but the name and address stay until the cancellation email is sent.
    CANCELLED = "cancelled", _("Cancelled")
    CONFIRMED = "confirmed", _("Confirmed")
    ERASED = "erased", _("Erased")


class TicketDayMemberErasedReason(models.TextChoices):
    PERSON = "person", _("Deleted by the person")
    EVENT_OVER = "event_over", _("Event over")
    CANCELLED = "cancelled", _("Ticket cancelled")
    ADMITTED_WITHOUT = "admitted_without", _("Admitted without membership")


class TicketDayMember(TimeStampedModel):
    """The person of one ticket. Their name and email are stored here and nowhere else.

    The row stays after a deletion, without personal data: it marks the ticket as "for another person".
    All writes of these data are in ``events.service.day_member_service``.
    """

    State = TicketDayMemberState
    ErasedReason = TicketDayMemberErasedReason

    ticket = models.OneToOneField("events.Ticket", on_delete=models.CASCADE, related_name="day_member")
    full_name = models.CharField(max_length=100, blank=True)
    # Not an EmailField: full_clean on save must never reject a stored address.
    email = models.CharField(max_length=254, blank=True)
    # The person's QR code. It is not the ticket id, so that a deletion can end it.
    code = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    state = models.CharField(max_length=20, choices=State.choices, default=State.WAITING)
    erased_reason = models.CharField(max_length=20, choices=ErasedReason.choices, blank=True)
    # ``{"scope", "event_id", "tier_id", "tier_name", "checkbox_id"}`` entries; the text is in ``CheckboxText``.
    shown_texts = models.JSONField(default=list, blank=True)
    emailed_at = models.DateTimeField(null=True, blank=True)
    email_failed_at = models.DateTimeField(null=True, blank=True)  # the email could not be sent
    # Keyed hashes of addresses that deleted their data, so that the buyer cannot enter them again for this
    # event. The clean-up after the event removes them.
    declined_email_hashes = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                # Literals: keep in sync with State (a nested Meta cannot see it). The random code stays after the
                # check-in, so that a second scan says "already checked in".
                condition=models.Q(state="waiting")
                | models.Q(state="cancelled", code__isnull=True)
                | (models.Q(full_name="", email="") & (models.Q(state="confirmed") | models.Q(code__isnull=True))),
                name="day_member_data_only_while_needed",
            ),
        ]

    def __str__(self) -> str:
        # The id only: the Django admin log stores this text.
        return str(self.id)


class DayMemberNoticeConfirmation(TimeStampedModel):
    """Evidence that an organizer confirmed the day member notice for a tier. Append-only.

    It outlives the tier and the account of the staff member, so it keeps their name and address.
    """

    organization = models.ForeignKey(
        "events.Organization", on_delete=models.CASCADE, related_name="day_member_notice_confirmations"
    )
    tier = models.ForeignKey(
        "events.TicketTier",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="day_member_notice_confirmations",
    )
    tier_name = models.CharField(max_length=255)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="day_member_notice_confirmations",
    )
    user_email = models.CharField(max_length=254)
    version = models.CharField(max_length=20)
    confirmed_at = models.DateTimeField()

    def __str__(self) -> str:
        return str(self.id)
