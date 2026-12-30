import typing as t

from django.contrib.auth.models import AnonymousUser
from django.contrib.gis.db import models
from django.utils import timezone

from accounts.models import RevelUser
from common.models import TimeStampedModel
from questionnaires.models import Questionnaire, QuestionnaireSubmission

from .event import Event
from .event_series import EventSeries
from .organization import Organization


class OrganizationQuestionnaireQueryset(models.QuerySet["OrganizationQuestionnaire"]):
    def get_queryset(self) -> t.Self:
        """Get the base OrganizationQuestionnaire queryset."""
        # Current time
        current_time = timezone.now()

        # Annotate with absolute time difference from now, order future first (ascending), past second (descending)
        event_qs = (
            Event.objects.exclude_templates()
            .select_related("city", "venue", "venue__city")
            .without_checkboxes()
            .annotate(
                is_future=models.Case(
                    models.When(start__gte=current_time, then=True),
                    default=False,
                    output_field=models.BooleanField(),
                ),
                time_diff=models.ExpressionWrapper(
                    models.F("start") - current_time,
                    output_field=models.DurationField(),
                ),
            )
            .order_by("-is_future", "time_diff")  # True > False, so future first
        )

        # Prefetch event_series with organization to avoid N+1 queries
        event_series_qs = EventSeries.objects.select_related("organization")

        return self.select_related("organization", "questionnaire").prefetch_related(
            models.Prefetch("events", queryset=event_qs),
            models.Prefetch("event_series", queryset=event_series_qs),
            "tiers",
        )

    def for_user(self, user: RevelUser | AnonymousUser) -> t.Self:
        """Return only OrganizationQuestionnaires whose organizations are visible to the given user."""
        visible_org_ids = Organization.objects.for_user(user).values("id")
        return self.get_queryset().filter(organization_id__in=visible_org_ids)

    def for_admin(self, user: RevelUser | AnonymousUser) -> t.Self:
        """Return OrganizationQuestionnaires the user administers (owns or staffs).

        Unlike :meth:`for_user` — a *visibility* filter that also returns every PUBLIC/UNLISTED
        organization — this restricts to organizations where the user is the owner or a staff
        member, so it is safe for admin-only listings that expose management metadata (e.g. the
        pending-evaluations backlog).

        Note: there is deliberately **no** Django superuser/staff fast-path here. Platform
        admins manage questionnaires through the Django admin panel; on this API surface they
        are treated like any other user (an org they neither own nor staff is not theirs to
        list), so their experience matches a regular org admin's.
        """
        if user.is_anonymous:
            return self.none()
        admin_org_ids = Organization.objects.filter(models.Q(owner=user) | models.Q(staff_members=user)).values("id")
        return self.get_queryset().filter(organization_id__in=admin_org_ids)

    def screening(self, *, event: t.Any, series: t.Any) -> t.Self:
        """Published admission questionnaires that screen an event: its own and those of its series.

        A questionnaire that is linked to both comes twice; add ``distinct()`` to list them.

        Args:
            event: The event id, or an ``OuterRef`` to it.
            series: The id of the event's series, an ``OuterRef`` to it, or None.
        """
        linked = models.Q(events=event)
        if series is not None:
            linked |= models.Q(event_series=series)
        return self.filter(
            linked,
            questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
            questionnaire__status=Questionnaire.QuestionnaireStatus.PUBLISHED,
        )


class OrganizationQuestionnaireManager(models.Manager["OrganizationQuestionnaire"]):
    def get_queryset(self) -> OrganizationQuestionnaireQueryset:
        """Get the base OrganizationQuestionnaire queryset."""
        return OrganizationQuestionnaireQueryset(self.model, using=self._db)

    def for_user(self, user: RevelUser | AnonymousUser) -> OrganizationQuestionnaireQueryset:
        """Return only OrganizationQuestionnaires whose organizations are visible to the given user."""
        return self.get_queryset().for_user(user)

    def for_admin(self, user: RevelUser | AnonymousUser) -> OrganizationQuestionnaireQueryset:
        """Return OrganizationQuestionnaires the user administers (owns or staffs)."""
        return self.get_queryset().for_admin(user)

    def screening(self, *, event: t.Any, series: t.Any) -> OrganizationQuestionnaireQueryset:
        """Published admission questionnaires that screen an event: its own and those of its series."""
        return self.get_queryset().screening(event=event, series=series)


class OrganizationQuestionnaire(TimeStampedModel):
    class QuestionnaireType(models.TextChoices):
        ADMISSION = "admission"
        MEMBERSHIP = "membership"
        FEEDBACK = "feedback"
        GENERIC = "generic"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="org_questionnaires")
    questionnaire = models.OneToOneField(Questionnaire, on_delete=models.CASCADE, related_name="org_questionnaires")
    event_series = models.ManyToManyField(EventSeries, related_name="org_questionnaires", blank=True)
    events = models.ManyToManyField(Event, related_name="org_questionnaires", blank=True)
    questionnaire_type = models.CharField(
        choices=QuestionnaireType.choices, default=QuestionnaireType.ADMISSION, max_length=20, db_index=True
    )
    max_submission_age = models.DurationField(
        null=True,
        blank=True,
        db_index=True,
        help_text="How long a completed submission remains valid before user must retake.",
    )
    members_exempt = models.BooleanField(default=False)
    per_event = models.BooleanField(
        default=False,
        help_text="When True, users must complete the questionnaire separately for each event.",
    )
    requires_evaluation = models.BooleanField(
        default=True,
        help_text="When False, submissions are not evaluated (no LLM, no manual review). "
        "Used for information-gathering questionnaires that gate access without judgment.",
    )

    objects = OrganizationQuestionnaireManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization", "questionnaire"], name="unique_organizationquestionnaire")
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.questionnaire_id} ({self.organization_id})"


class EventQuestionnaireSubmission(TimeStampedModel):
    """Tracks questionnaire submissions per user per event.

    This model tracks all questionnaire submissions but only enforces uniqueness
    for FEEDBACK questionnaires (users can only submit feedback once per event).
    Other questionnaire types (admission, membership, generic) allow multiple
    submissions to support retakes after rejection.

    The questionnaire_type field is denormalized from OrganizationQuestionnaire
    to support the conditional unique constraint without expensive JOINs.
    """

    def __str__(self) -> str:
        return f"{self.user} - {self.event.name} - {self.questionnaire_type}"

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="questionnaire_submissions")
    user = models.ForeignKey(RevelUser, on_delete=models.CASCADE, related_name="event_questionnaire_submissions")
    questionnaire = models.ForeignKey(
        Questionnaire, on_delete=models.CASCADE, related_name="event_questionnaire_submissions"
    )
    submission = models.OneToOneField(
        QuestionnaireSubmission, on_delete=models.CASCADE, related_name="event_questionnaire"
    )
    questionnaire_type = models.CharField(
        choices=OrganizationQuestionnaire.QuestionnaireType.choices,
        max_length=20,
        db_index=True,
    )
    # A secret: no API response, export, admin form, log or notification context has it (not editable: no export).
    guest_link = models.ForeignKey(
        "events.EventToken",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        db_constraint=False,  # staff can delete the link while a guest confirms: neither of them must fail
        related_name="+",
        help_text="The invitation link that a guest sent the answers with. The result email uses it (#2118).",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "event"], name="evtqsub_user_event_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "user", "questionnaire"],
                condition=models.Q(questionnaire_type=OrganizationQuestionnaire.QuestionnaireType.FEEDBACK),
                name="unique_feedback_questionnaire_per_user_event",
            )
        ]
