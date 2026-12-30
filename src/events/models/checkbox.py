"""Answers to the checkboxes of events and ticket tiers, and the texts a guest was shown (#2071)."""

import typing as t

from django.conf import settings
from django.contrib.gis.db import models

from common.models import TimeStampedModel


class CheckboxAnswer(t.TypedDict):
    """One answered checkbox, stored in ``CheckboxAcceptance.answers``. Ids are strings."""

    scope: t.Literal["event", "tier"]
    event_id: str
    tier_id: str | None  # None for event scope
    tier_name: str  # empty for event scope
    text: str
    required: bool
    accepted: bool


class CheckboxAcceptance(TimeStampedModel):
    """The answers of one purchase (tickets or series pass) or of one RSVP "yes".

    Immutable after creation. ``answers`` is a list of ``CheckboxAnswer``. Its ``text`` is the server's own
    copy of what was shown. It is deliberately NOT in the markdown registries, so a re-sanitize never
    rewrites it.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="checkbox_acceptances")
    event = models.ForeignKey(
        "events.Event", on_delete=models.CASCADE, null=True, blank=True, related_name="checkbox_acceptances"
    )
    rsvp = models.ForeignKey(
        "events.EventRSVP", on_delete=models.CASCADE, null=True, blank=True, related_name="checkbox_acceptances"
    )
    held_pass = models.ForeignKey(
        "events.HeldSeriesPass", on_delete=models.CASCADE, null=True, blank=True, related_name="checkbox_acceptances"
    )
    answers = models.JSONField()
    # For a guest this is the checkout time, so it can be earlier than ``created_at``.
    answered_at = models.DateTimeField()

    class Meta:
        ordering = ["-answered_at"]

    def __str__(self) -> str:
        return f"Checkbox answers {self.id} ({self.user_id})"


class CheckboxText(models.Model):
    """A checkbox text that a checkout showed, so a guest's emailed confirmation can store it.

    Immutable. ``id`` is ``events.utils.checkboxes.checkbox_id(text)``, so there is one row per different
    text. Organizer text only, no personal data.
    """

    id = models.UUIDField(primary_key=True, editable=False)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return str(self.id)
