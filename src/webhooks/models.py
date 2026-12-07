"""Outbound webhooks: destinations, the event outbox, and per-destination deliveries."""

import json
import typing as t

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models.functions import Now
from django.utils import timezone
from encrypted_fields.fields import EncryptedTextField
from simple_history.models import HistoricalRecords

from common.models import TimeStampedModel


class Destination(TimeStampedModel):
    """A place that receives outbound events (a Discord channel, a Pushover user)."""

    class Scope(models.TextChoices):
        OPERATOR = "operator", "Operator"
        ORGANIZATION = "organization", "Organization"

    class Provider(models.TextChoices):
        DISCORD = "discord", "Discord"
        PUSHOVER = "pushover", "Pushover"
        SLACK = "slack", "Slack"
        GENERIC = "generic", "Generic"

    class SummaryCadence(models.TextChoices):
        OFF = "off", "Off"
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    scope = models.CharField(max_length=16, choices=Scope.choices)
    organization = models.ForeignKey(
        "events.Organization",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="webhook_destinations",
    )
    provider = models.CharField(max_length=16, choices=Provider.choices)
    name = models.CharField(max_length=100)
    credentials = EncryptedTextField(help_text="JSON string. Use get_credentials() and set_credentials().")
    target_hint = models.CharField(max_length=64, blank=True, default="", db_default="")
    event_types = ArrayField(models.CharField(max_length=64), blank=True, default=list, db_default=[])
    summary_cadence = models.CharField(
        max_length=8, choices=SummaryCadence.choices, default=SummaryCadence.OFF, db_default=SummaryCadence.OFF
    )
    summary_hour = models.PositiveSmallIntegerField(default=8, db_default=8, validators=[MaxValueValidator(23)])
    timezone = models.CharField(max_length=64, default="Europe/Vienna", db_default="Europe/Vienna")
    send_empty_summary = models.BooleanField(default=False, db_default=False)
    include_pii = models.BooleanField(default=False, db_default=False)
    enabled = models.BooleanField(default=True, db_default=True)
    consecutive_failures = models.PositiveIntegerField(default=0, db_default=0)
    first_failure_at = models.DateTimeField(null=True, blank=True)
    paused_until = models.DateTimeField(null=True, blank=True)
    disabled_reason = models.CharField(max_length=200, blank=True, default="", db_default="")
    owner_review_required = models.BooleanField(
        default=False,
        db_default=False,
        help_text="An ownership transfer holds this destination for the new owner. Only the owner can enable it.",
    )
    attendee_names_enabled_at = models.DateTimeField(null=True, blank=True)
    attendee_names_enabled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    attendee_names_terms_version = models.CharField(max_length=32, blank=True, default="", db_default="")

    history = HistoricalRecords(excluded_fields=["credentials"])

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(scope="operator", organization__isnull=True)
                    | models.Q(scope="organization", organization__isnull=False)
                ),
                name="webhooks_destination_scope_org_consistent",
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.target_hint})"

    def get_credentials(self) -> dict[str, t.Any]:
        """Return the decrypted credentials as a dict."""
        return t.cast(dict[str, t.Any], json.loads(self.credentials))

    def set_credentials(self, data: dict[str, t.Any]) -> None:
        """Store the credentials as a JSON string. Does not save."""
        self.credentials = json.dumps(data)


class OutboundEvent(TimeStampedModel):
    """An outbox row. Written in the caller's transaction, then fanned out to deliveries."""

    type = models.CharField(max_length=64)
    organization = models.ForeignKey(
        "events.Organization",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="outbound_events",
    )
    payload = models.JSONField(blank=True)
    dedup_key = models.CharField(max_length=200, unique=True)
    fanned_out_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        # created_at is already indexed by TimeStampedModel, which serves the retention sweep.
        indexes = [
            models.Index(
                fields=["created_at"],
                condition=models.Q(fanned_out_at__isnull=True),
                name="webhooks_event_unfanned_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.type} ({self.dedup_key})"


class DeliveryStatus(models.TextChoices):
    """State of a delivery.

    Module-level with a distinct name so its OpenAPI component doesn't collide with other
    ``Status`` enums (#782); ``Delivery.Status`` aliases it.
    """

    PENDING = "pending", "Pending"
    SENDING = "sending", "Sending"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    SKIPPED = "skipped", "Skipped"


class Delivery(TimeStampedModel):
    """One event for one destination, with its retry state."""

    Status = DeliveryStatus

    event = models.ForeignKey(OutboundEvent, on_delete=models.CASCADE, related_name="deliveries")
    destination = models.ForeignKey(Destination, on_delete=models.CASCADE, related_name="deliveries")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0, db_default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_default=Now())
    last_status = models.PositiveSmallIntegerField(null=True, blank=True)
    error_class = models.CharField(max_length=64, blank=True, default="", db_default="")
    duration_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "deliveries"
        constraints = [models.UniqueConstraint(fields=["event", "destination"], name="webhooks_delivery_unique")]
        indexes = [
            models.Index(
                fields=["destination", "next_attempt_at"],
                condition=models.Q(status__in=["pending", "sending"]),
                name="webhooks_delivery_due_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.event_id} -> {self.destination_id} ({self.status})"


class AttendeeNameObjection(TimeStampedModel):
    """The attendee objects to organizations receiving their name through webhooks (GDPR Art. 21).

    While the row exists, no name of this user is sent.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="attendee_name_objection"
    )

    def __str__(self) -> str:
        return f"objection of user {self.user_id}"
