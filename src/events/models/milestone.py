"""Facts recorded once per organization."""

import typing as t

from django.contrib.gis.db import models

from common.models import TimeStampedModel

if t.TYPE_CHECKING:
    from .organization import Organization


class OrganizationMilestone(TimeStampedModel):
    """A fact recorded once per organization. It is used to send "first" operator events exactly once."""

    class Kind(models.TextChoices):
        FIRST_EVENT_PUBLISHED = "first_event_published"
        STRIPE_CONNECTED = "stripe_connected"

    organization = models.ForeignKey("events.Organization", on_delete=models.CASCADE, related_name="milestones")
    kind = models.CharField(max_length=32, choices=Kind.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization", "kind"], name="unique_organization_milestone"),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id}: {self.kind}"

    @classmethod
    def record(cls, organization: "Organization", kind: "OrganizationMilestone.Kind") -> bool:
        """Record a milestone once. Return True when this call inserted it.

        The insert ignores a conflict, so a second call, or a concurrent one, inserts nothing and returns False.
        It never raises ``IntegrityError``, so the caller's transaction stays usable.

        Args:
            organization: The organization that reached the milestone.
            kind: The milestone kind.

        Returns:
            True when this call recorded the milestone, False when it already existed.
        """
        row = OrganizationMilestone(organization=organization, kind=kind)
        OrganizationMilestone.objects.bulk_create([row], ignore_conflicts=True)
        return OrganizationMilestone.objects.filter(pk=row.pk).exists()
