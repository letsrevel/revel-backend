"""Event questionnaire submission service.

This module provides functions for submitting questionnaires through the events
endpoint with atomic tracking. It handles creating both the QuestionnaireSubmission
and EventQuestionnaireSubmission records in a single transaction, as well as
aggregate summary statistics for questionnaire results.
"""

from __future__ import annotations

import typing as t
from uuid import UUID

from django.conf import settings
from django.db import models, transaction
from django.db.models import Avg, Count, Max, Min, Q, QuerySet
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.models import RevelUser
from common.utils import get_or_create_with_race_protection, on_commit_independent, update_db_instance
from events.models import Event, EventQuestionnaireSubmission, EventSeries, Organization, OrganizationQuestionnaire
from events.schema import OrganizationQuestionnaireCreateSchema, OrganizationQuestionnaireUpdateSchema
from events.schema.pronouns import EventPronounDistributionSchema, PronounCountSchema
from events.schema.questionnaire import (
    McOptionStatSchema,
    McQuestionStatSchema,
    QuestionnaireSummarySchema,
    ScoreStatsSchema,
    StatusBreakdownSchema,
)
from questionnaires.models import (
    MultipleChoiceOption,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
    SubmissionSourceEventMetadata,
)
from questionnaires.schema import QuestionnaireSubmissionSchema
from questionnaires.service.questionnaire_service import QuestionnaireService
from questionnaires.service.submission_service import SubmissionService, lock_submissions_of
from questionnaires.tasks import evaluate_questionnaire_submission
from questionnaires.utils.retake_policy import RetakeVerdict, approval_is_stale, evaluate_retake_policy

if t.TYPE_CHECKING:
    from datetime import datetime

    from common.models import FileExport
    from events.filters import SubmissionFilterSchema

# Fields that are NOT copied from an OrganizationQuestionnaire wrapper when
# duplicating. Everything else in ``_meta.concrete_fields`` is copied so that
# new wrapper fields propagate automatically without touching this constant.
_OQ_EXCLUDED: frozenset[str] = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "organization",
        "organization_id",
        "questionnaire",
        "questionnaire_id",
    }
)


def _validate_admission_resubmission(
    *,
    user: RevelUser,
    event: Event,
    org_questionnaire: OrganizationQuestionnaire,
) -> None:
    """Validate that user can submit an admission questionnaire.

    Mirrors the eligibility gate logic from QuestionnaireGate to ensure
    consistent validation at submission time.

    Note:
        The staleness and retake rules themselves live in
        :mod:`questionnaires.utils.retake_policy`, shared with
        ``QuestionnaireGate`` in ``events/service/event_manager/gates.py``;
        only the HTTP shaping differs between the two.

    Raises:
        HttpError: If user cannot submit due to pending/approved/rejected status.
    """
    questionnaire = org_questionnaire.questionnaire

    # The same READY submissions as the gate reads, newest first: all events share them, unless the
    # questionnaire is answered separately for each event.
    submissions = QuestionnaireSubmission.objects.ready().filter(user=user, questionnaire=questionnaire)
    if org_questionnaire.per_event:
        submissions = submissions.filter(event_questionnaire__event=event)
    existing_submissions = list(submissions.select_related("evaluation"))

    if not existing_submissions:
        return  # No previous submissions, allow

    # When evaluation is not required, only block if user already has a READY submission
    if not org_questionnaire.requires_evaluation:
        raise HttpError(400, str(_("You have already submitted this questionnaire.")))

    # Check the latest submission's evaluation status
    latest = existing_submissions[0]
    evaluation = getattr(latest, "evaluation", None)

    # Case 1: No evaluation yet (pending async task) or PENDING_REVIEW
    if evaluation is None or evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW:
        raise HttpError(400, str(_("You have a submission pending evaluation.")))

    # Case 2: Already approved
    if evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED:
        if approval_is_stale(org_questionnaire.max_submission_age, evaluation.updated_at):
            # max_submission_age elapsed: the gate asks for a fresh submission again.
            return
        raise HttpError(400, str(_("Your questionnaire has already been approved.")))

    # Case 3: Rejected - apply the shared retake policy (attempts cap, then cooldown).
    if evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED:
        decision = evaluate_retake_policy(
            questionnaire,
            # submitted_at is guaranteed to be set for READY submissions (see QuestionnaireSubmission.save())
            last_submitted_at=t.cast("datetime", latest.submitted_at),
            attempts=len(existing_submissions),
        )
        if decision.verdict is RetakeVerdict.ATTEMPTS_EXHAUSTED:
            raise HttpError(400, str(_("You have reached the maximum number of attempts.")))
        if decision.verdict is RetakeVerdict.COOLDOWN:
            raise HttpError(400, str(_("You can retry after %(retry_on)s.") % {"retry_on": decision.retry_on}))

        # Cooldown elapsed (or no cooldown) and attempts remaining - allow submission


@transaction.atomic
def submit_event_questionnaire(
    *,
    user: RevelUser,
    event: Event,
    questionnaire_service: SubmissionService,
    org_questionnaire: OrganizationQuestionnaire,
    submission_schema: QuestionnaireSubmissionSchema,
    guest_batch: str | None = None,
) -> QuestionnaireSubmission:
    """Submit a questionnaire for an event with atomic tracking.

    Creates both the QuestionnaireSubmission and EventQuestionnaireSubmission
    tracking record in a single atomic transaction.

    Args:
        user: The user submitting the questionnaire.
        event: The event the questionnaire is being submitted for.
        questionnaire_service: The SubmissionService instance for the questionnaire.
        org_questionnaire: The OrganizationQuestionnaire wrapper.
        submission_schema: The submission data from the user.
        guest_batch: Id of the request of a guest that sent these answers.

    Returns:
        The created QuestionnaireSubmission.

    Raises:
        HttpError: If user cannot submit an admission questionnaire due to
            pending/approved/rejected status or retake restrictions.
    """
    if submission_schema.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY:
        # Serialise the user's READY submissions for this questionnaire before the attempt cap is read.
        lock_submissions_of(user.id, org_questionnaire.questionnaire_id)

    # Validate admission questionnaire resubmission eligibility
    if (
        submission_schema.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY
        and org_questionnaire.questionnaire_type == OrganizationQuestionnaire.QuestionnaireType.ADMISSION
    ):
        _validate_admission_resubmission(user=user, event=event, org_questionnaire=org_questionnaire)

    # Build source event metadata to store with the submission
    source_event: SubmissionSourceEventMetadata = {
        "event_id": str(event.id),
        "event_name": event.name,
        "event_start": event.start.isoformat() if event.start else "",
    }

    # Create the questionnaire submission (this is also atomic internally)
    db_submission = questionnaire_service.submit(
        user, submission_schema, source_event=source_event, guest_batch=guest_batch
    )

    # Create tracking record for ALL questionnaire types when status=ready
    if submission_schema.status == QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY:
        if org_questionnaire.questionnaire_type == OrganizationQuestionnaire.QuestionnaireType.FEEDBACK:
            # For feedback: use race protection to enforce uniqueness (one submission per user/event)
            get_or_create_with_race_protection(
                EventQuestionnaireSubmission,
                Q(user=user, event=event, questionnaire=org_questionnaire.questionnaire),
                {
                    "user": user,
                    "event": event,
                    "questionnaire": org_questionnaire.questionnaire,
                    "submission": db_submission,
                    "questionnaire_type": org_questionnaire.questionnaire_type,
                },
            )
        else:
            # For other types (admission, membership, generic): always create
            # a new record since multiple submissions are allowed
            EventQuestionnaireSubmission.objects.create(
                user=user,
                event=event,
                questionnaire=org_questionnaire.questionnaire,
                submission=db_submission,
                questionnaire_type=org_questionnaire.questionnaire_type,
            )

    return db_submission


def queue_evaluation(
    submission: QuestionnaireSubmission,
    org_questionnaire: OrganizationQuestionnaire,
    questionnaire: Questionnaire,
) -> None:
    """Queue the automatic evaluation of a submission at commit, when it needs one.

    Args:
        submission: The submission.
        org_questionnaire: The OrganizationQuestionnaire wrapper.
        questionnaire: The questionnaire of the submission.
    """
    if (
        org_questionnaire.questionnaire_type == OrganizationQuestionnaire.QuestionnaireType.FEEDBACK
        or not org_questionnaire.requires_evaluation
        or submission.status != QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY
        or questionnaire.evaluation_mode
        not in (
            Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC,
            Questionnaire.QuestionnaireEvaluationMode.HYBRID,
        )
    ):
        return
    # Independent: one click can queue several evaluations, and a failed publish must not stop the others.
    on_commit_independent(
        lambda: evaluate_questionnaire_submission.delay(str(submission.pk)),
        "questionnaire_evaluation_enqueue_failed",
        submission_id=str(submission.pk),
    )


def _build_scoped_submission_qs(
    questionnaire_id: UUID,
    event_id: UUID | None,
    event_series_id: UUID | None,
) -> QuerySet[QuestionnaireSubmission]:
    """Build the base queryset of READY submissions, optionally scoped by event or series."""
    base_qs = QuestionnaireSubmission.objects.filter(
        questionnaire_id=questionnaire_id,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )

    if event_id is not None:
        sub_ids = EventQuestionnaireSubmission.objects.filter(
            questionnaire_id=questionnaire_id,
            event_id=event_id,
        ).values("submission_id")
        base_qs = base_qs.filter(id__in=sub_ids)
    elif event_series_id is not None:
        evt_ids = Event.objects.exclude_templates().filter(event_series_id=event_series_id).values("id")
        sub_ids = EventQuestionnaireSubmission.objects.filter(
            questionnaire_id=questionnaire_id,
            event_id__in=evt_ids,
        ).values("submission_id")
        base_qs = base_qs.filter(id__in=sub_ids)

    return base_qs


def aggregate_mc_distributions(
    questionnaire_id: UUID,
    base_qs: QuerySet[QuestionnaireSubmission],
) -> list[McQuestionStatSchema]:
    """Compute multiple-choice answer distributions for a questionnaire.

    Public reusable helper — also called from :mod:`polls.service.aggregation`
    to compute MC stats for poll results.

    Args:
        questionnaire_id: Questionnaire whose MC questions should be
            tallied.
        base_qs: Submission queryset that scopes the counts (e.g. only
            READY submissions for a given poll/event).

    Returns:
        One ``McQuestionStatSchema`` per MC question, with per-option
        counts ordered by ``question.order`` then ``option.order``.
    """
    submission_ids = base_qs.values("id")
    mc_options = (
        MultipleChoiceOption.objects.filter(question__questionnaire_id=questionnaire_id)
        .values(
            "id",
            "option",
            "is_correct",
            "order",
            "question_id",
            "question__question",
            "question__order",
        )
        .annotate(
            count=Count(
                "answers",
                filter=Q(answers__submission_id__in=submission_ids),
            )
        )
        .order_by("question__order", "order")
    )

    questions_map: dict[UUID, McQuestionStatSchema] = {}
    for row in mc_options:
        qid = row["question_id"]
        if qid not in questions_map:
            questions_map[qid] = McQuestionStatSchema(
                question_id=qid,
                question_text=row["question__question"],
                options=[],
            )
        questions_map[qid].options.append(
            McOptionStatSchema(
                option_id=row["id"],
                option_text=row["option"],
                is_correct=row["is_correct"],
                count=row["count"],
            )
        )

    return list(questions_map.values())


def _aggregate_pronoun_distribution(
    base_qs: QuerySet[QuestionnaireSubmission],
) -> EventPronounDistributionSchema:
    """Compute pronoun distribution for users who submitted the questionnaire."""
    user_ids = base_qs.values_list("user_id", flat=True).distinct()
    pronoun_rows = (
        RevelUser.objects.filter(id__in=user_ids).values("pronouns").annotate(count=Count("id")).order_by("-count")
    )

    pronoun_dist: list[PronounCountSchema] = []
    total_with_pronouns = 0
    total_without_pronouns = 0
    for row in pronoun_rows:
        if row["pronouns"]:
            pronoun_dist.append(PronounCountSchema(pronouns=row["pronouns"], count=row["count"]))
            total_with_pronouns += row["count"]
        else:
            total_without_pronouns = row["count"]

    return EventPronounDistributionSchema(
        distribution=pronoun_dist,
        total_with_pronouns=total_with_pronouns,
        total_without_pronouns=total_without_pronouns,
        total_attendees=total_with_pronouns + total_without_pronouns,
    )


def get_questionnaire_summary(
    *,
    questionnaire_id: UUID,
    event_id: UUID | None = None,
    event_series_id: UUID | None = None,
) -> QuestionnaireSummarySchema:
    """Compute aggregate statistics for a questionnaire's submissions.

    Uses ID materialization to avoid cartesian products. Optionally filters
    submissions by event or event series.

    Args:
        questionnaire_id: The underlying Questionnaire ID.
        event_id: Optional event filter.
        event_series_id: Optional event series filter.

    Returns:
        A QuestionnaireSummarySchema with counts, score stats, and MC distributions.

    Raises:
        HttpError: If both event_id and event_series_id are provided.
    """
    if event_id is not None and event_series_id is not None:
        raise HttpError(400, str(_("Cannot filter by both event_id and event_series_id.")))

    base_qs = _build_scoped_submission_qs(questionnaire_id, event_id, event_series_id)

    # Per-submission aggregation (single query, OneToOne JOIN)
    EvalStatus = QuestionnaireEvaluation.QuestionnaireEvaluationStatus
    stats = base_qs.aggregate(
        total=Count("id"),
        unique_users=Count("user_id", distinct=True),
        approved=Count("id", filter=Q(evaluation__status=EvalStatus.APPROVED)),
        rejected=Count("id", filter=Q(evaluation__status=EvalStatus.REJECTED)),
        pending_review=Count("id", filter=Q(evaluation__status=EvalStatus.PENDING_REVIEW)),
        not_evaluated=Count("id", filter=Q(evaluation__isnull=True)),
        avg_score=Avg("evaluation__score", filter=Q(evaluation__score__isnull=False)),
        min_score=Min("evaluation__score", filter=Q(evaluation__score__isnull=False)),
        max_score=Max("evaluation__score", filter=Q(evaluation__score__isnull=False)),
    )

    # Per-user aggregation (latest submission per user via DISTINCT ON)
    latest_per_user_ids = base_qs.order_by("user_id", "-submitted_at", "-id").distinct("user_id").values("id")
    per_user_stats = QuestionnaireSubmission.objects.filter(
        id__in=latest_per_user_ids,
    ).aggregate(
        approved=Count("id", filter=Q(evaluation__status=EvalStatus.APPROVED)),
        rejected=Count("id", filter=Q(evaluation__status=EvalStatus.REJECTED)),
        pending_review=Count("id", filter=Q(evaluation__status=EvalStatus.PENDING_REVIEW)),
        not_evaluated=Count("id", filter=Q(evaluation__isnull=True)),
    )

    return QuestionnaireSummarySchema(
        total_submissions=stats["total"],
        unique_users=stats["unique_users"],
        by_status=StatusBreakdownSchema(
            approved=stats["approved"],
            rejected=stats["rejected"],
            pending_review=stats["pending_review"],
            not_evaluated=stats["not_evaluated"],
        ),
        by_status_per_user=StatusBreakdownSchema(
            approved=per_user_stats["approved"],
            rejected=per_user_stats["rejected"],
            pending_review=per_user_stats["pending_review"],
            not_evaluated=per_user_stats["not_evaluated"],
        ),
        score_stats=ScoreStatsSchema(
            avg=stats["avg_score"],
            min=stats["min_score"],
            max=stats["max_score"],
        ),
        mc_question_stats=aggregate_mc_distributions(questionnaire_id, base_qs),
        pronoun_distribution=_aggregate_pronoun_distribution(base_qs),
    )


def validate_feedback_requires_evaluation(
    questionnaire_type: OrganizationQuestionnaire.QuestionnaireType,
    requires_evaluation: bool,
) -> None:
    """Raise 400 if a feedback questionnaire is configured to require evaluation."""
    if questionnaire_type == OrganizationQuestionnaire.QuestionnaireType.FEEDBACK and requires_evaluation:
        raise HttpError(400, str(_("Feedback questionnaires cannot require evaluation.")))


def _validate_membership_retype(
    org_questionnaire: "models.Model",  # OrganizationQuestionnaire
    new_type: OrganizationQuestionnaire.QuestionnaireType | None,
) -> None:
    """Raise 400 if a membership questionnaire still in use would be retyped.

    ``Organization.clean()`` and ``MembershipTier.clean()`` require their membership
    questionnaire to be of type MEMBERSHIP; retyping one in use would make every later
    save of the referencing organization or tier fail validation.

    The row lock serializes this check with ``validate_membership_questionnaire``, which
    takes the same lock before an organization or tier is pointed at the questionnaire.
    """
    oq = t.cast(OrganizationQuestionnaire, org_questionnaire)
    if new_type is None or new_type == OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP:
        return
    OrganizationQuestionnaire.objects.select_for_update().filter(pk=oq.pk).exists()
    if oq.default_for_organizations.exists():
        raise HttpError(
            400,
            str(
                _(
                    "This questionnaire is the organization's default membership questionnaire. "
                    "Unset it before changing its type."
                )
            ),
        )
    if oq.tiers.exists():
        raise HttpError(
            400,
            str(
                _(
                    "This questionnaire is used by one or more membership tiers. "
                    "Remove it from those tiers before changing its type."
                )
            ),
        )


@transaction.atomic
def update_organization_questionnaire(
    org_questionnaire: "models.Model",  # OrganizationQuestionnaire
    payload: OrganizationQuestionnaireUpdateSchema,
) -> "models.Model":
    """Update organization questionnaire and its underlying questionnaire.

    Handles updating both OrganizationQuestionnaire wrapper fields and the underlying
    Questionnaire fields, including necessary type conversions. Uses update_db_instance
    for transaction safety and row-level locking.

    Args:
        org_questionnaire: The OrganizationQuestionnaire instance to update
        payload: The update payload containing fields to modify

    Returns:
        The updated OrganizationQuestionnaire instance
    """
    # Validate feature flag: block LLM evaluation modes when the questionnaire has free-text questions
    if not settings.FEATURE_LLM_EVALUATION and payload.evaluation_mode in [
        Questionnaire.QuestionnaireEvaluationMode.AUTOMATIC,
        Questionnaire.QuestionnaireEvaluationMode.HYBRID,
    ]:
        questionnaire = org_questionnaire.questionnaire  # type: ignore[attr-defined]
        has_free_text = questionnaire.freetextquestion_questions.exists()
        if not has_free_text:
            has_free_text = any(section.freetextquestion_questions.exists() for section in questionnaire.sections.all())
        if has_free_text:
            raise HttpError(400, str(_("LLM evaluation is not available.")))

    _validate_membership_retype(org_questionnaire, payload.questionnaire_type)

    # Extract questionnaire-specific fields with type conversions
    questionnaire_kwargs = {}
    payload_dict = payload.model_dump(exclude_unset=True)

    # Map fields that belong to Questionnaire
    questionnaire_field_names = {
        "name",
        "min_score",
        "shuffle_questions",
        "shuffle_sections",
        "evaluation_mode",
        "llm_guidelines",
        "max_attempts",
        "can_retake_after",
    }
    for field_name in questionnaire_field_names:
        if field_name in payload_dict:
            questionnaire_kwargs[field_name] = payload_dict[field_name]

    # Update the underlying Questionnaire if there are changes
    if questionnaire_kwargs:
        update_db_instance(
            org_questionnaire.questionnaire,  # type: ignore[attr-defined]
            payload=None,
            exclude_unset=False,
            exclude_defaults=False,
            **questionnaire_kwargs,
        )

    # Extract OrganizationQuestionnaire-specific fields
    org_kwargs = {}
    org_field_names = {"max_submission_age", "questionnaire_type", "members_exempt", "per_event", "requires_evaluation"}
    for field_name in org_field_names:
        if field_name in payload_dict:
            org_kwargs[field_name] = payload_dict[field_name]

    # Validate: feedback questionnaires cannot require evaluation
    effective_type = org_kwargs.get("questionnaire_type", org_questionnaire.questionnaire_type)  # type: ignore[attr-defined]
    effective_requires_eval = org_kwargs.get("requires_evaluation", org_questionnaire.requires_evaluation)  # type: ignore[attr-defined]
    validate_feedback_requires_evaluation(
        t.cast(OrganizationQuestionnaire.QuestionnaireType, effective_type),
        t.cast(bool, effective_requires_eval),
    )

    # Update OrganizationQuestionnaire if there are changes
    if org_kwargs:
        org_questionnaire = update_db_instance(
            org_questionnaire, payload=None, exclude_unset=False, exclude_defaults=False, **org_kwargs
        )

    # Refresh to get updated related questionnaire
    org_questionnaire.refresh_from_db()

    return org_questionnaire


@transaction.atomic
def create_org_questionnaire(
    organization: Organization,
    payload: OrganizationQuestionnaireCreateSchema,
) -> OrganizationQuestionnaire:
    """Create a questionnaire and its OrganizationQuestionnaire wrapper atomically.

    Validates that feedback questionnaires cannot require evaluation, creates the underlying
    Questionnaire (with its sections/questions/options), then wraps it in an
    OrganizationQuestionnaire bound to the given organization.

    Args:
        organization: The organization that will own the questionnaire.
        payload: The create schema with both Questionnaire and OrganizationQuestionnaire fields.

    Returns:
        The created OrganizationQuestionnaire.

    Raises:
        HttpError: 400 if the configuration is invalid (e.g. feedback + requires_evaluation).
    """
    validate_feedback_requires_evaluation(payload.questionnaire_type, payload.requires_evaluation)
    questionnaire = QuestionnaireService.create_questionnaire(payload)
    return OrganizationQuestionnaire.objects.create(
        organization=organization,
        questionnaire=questionnaire,
        max_submission_age=payload.max_submission_age,
        questionnaire_type=payload.questionnaire_type,
        members_exempt=payload.members_exempt,
        per_event=payload.per_event,
        requires_evaluation=payload.requires_evaluation,
    )


def set_status(
    org_questionnaire: OrganizationQuestionnaire,
    status: Questionnaire.QuestionnaireStatus,
) -> OrganizationQuestionnaire:
    """Update the status of the underlying Questionnaire.

    Args:
        org_questionnaire: The OrganizationQuestionnaire wrapping the questionnaire to update.
        status: The target status (DRAFT, READY, PUBLISHED).

    Returns:
        The refreshed OrganizationQuestionnaire with updated nested questionnaire status.
    """
    org_questionnaire.questionnaire.status = status
    org_questionnaire.questionnaire.save(update_fields=["status"])
    org_questionnaire.refresh_from_db()
    return org_questionnaire


@transaction.atomic
def replace_events(
    org_questionnaire: OrganizationQuestionnaire,
    event_ids: list[UUID],
) -> OrganizationQuestionnaire:
    """Replace the set of events assigned to this questionnaire.

    Validates that every supplied event id belongs to the same organization as the
    questionnaire before performing the batch assignment. Links to recurring-series
    template events are never removed: reads hide templates, so a caller cannot send
    their ids back, and generated occurrences copy the template's links.

    Args:
        org_questionnaire: The OrganizationQuestionnaire to update.
        event_ids: The complete list of visible event ids that should be assigned.

    Returns:
        The OrganizationQuestionnaire with its events relationship replaced.

    Raises:
        HttpError: 400 if any id does not match an event in the questionnaire's organization.
    """
    events = Event.objects.filter(pk__in=event_ids, organization=org_questionnaire.organization)
    if events.count() != len(set(event_ids)):
        raise HttpError(400, str(_("One or more events do not exist or belong to this organization.")))

    # Not ``set()``: it has to write the hidden template links back, which can undo a concurrent unlink.
    # Read from ``Event``: ``org_questionnaire.events`` can keep the filter of the caller's prefetch.
    linked = Event.objects.filter(org_questionnaires=org_questionnaire, is_template=False)
    org_questionnaire.events.remove(*linked.exclude(pk__in=event_ids))
    org_questionnaire.events.add(*events)
    return org_questionnaire


def replace_event_series(
    org_questionnaire: OrganizationQuestionnaire,
    event_series_ids: list[UUID],
) -> OrganizationQuestionnaire:
    """Replace the set of event series assigned to this questionnaire.

    Validates that every supplied event series id belongs to the same organization as the
    questionnaire before performing the batch assignment.

    Args:
        org_questionnaire: The OrganizationQuestionnaire to update.
        event_series_ids: The complete list of event series ids that should be assigned.

    Returns:
        The OrganizationQuestionnaire with its event_series relationship replaced.

    Raises:
        HttpError: 400 if any id does not match a series in the questionnaire's organization.
    """
    series = EventSeries.objects.filter(pk__in=event_series_ids, organization=org_questionnaire.organization)
    if series.count() != len(set(event_series_ids)):
        raise HttpError(400, str(_("One or more event series do not exist or belong to this organization.")))

    org_questionnaire.event_series.set(series)
    return org_questionnaire


@transaction.atomic
def duplicate_organization_questionnaire(
    template: OrganizationQuestionnaire,
    new_name: str,
    *,
    copy_associations: bool = False,
) -> OrganizationQuestionnaire:
    """Duplicate an ``OrganizationQuestionnaire`` within the same organization.

    Creates a deep copy of the underlying ``Questionnaire`` (via
    ``duplicate_questionnaire_content``) and wraps it in a new
    ``OrganizationQuestionnaire`` belonging to the same organization.

    Args:
        template: The ``OrganizationQuestionnaire`` to copy from.
        new_name: Name for the new questionnaire.
        copy_associations: When ``True``, the new wrapper is linked to the same
            events and event_series as the template.  When ``False`` (the
            default), the new wrapper starts unattached.

    Returns:
        The newly created ``OrganizationQuestionnaire`` (DRAFT status).
    """
    from questionnaires.service import collect_concrete_field_values, duplicate_questionnaire_content

    # Deep-copy the questionnaire content (DRAFT status, new name).
    new_questionnaire = duplicate_questionnaire_content(template.questionnaire, new_name=new_name)

    # Collect OrganizationQuestionnaire wrapper fields (everything except
    # id/timestamps, organization, questionnaire, and M2M).
    oq_kwargs = collect_concrete_field_values(template, _OQ_EXCLUDED)

    new_oq = OrganizationQuestionnaire.objects.create(
        organization=template.organization,
        questionnaire=new_questionnaire,
        **oq_kwargs,
    )

    if copy_associations:
        new_oq.events.set(template.events.all())
        new_oq.event_series.set(template.event_series.all())

    return new_oq


def start_submissions_export(
    org_questionnaire: OrganizationQuestionnaire,
    requested_by: RevelUser,
    event_id: UUID | None = None,
    event_series_id: UUID | None = None,
) -> "FileExport":
    """Create a FileExport record for questionnaire submissions and dispatch the export task.

    Args:
        org_questionnaire: The questionnaire whose submissions should be exported.
        requested_by: The user requesting the export (recorded on the FileExport).
        event_id: Optional event id to scope the export to a single event.
        event_series_id: Optional event series id to scope the export to a series.

    Returns:
        The newly-created FileExport in PENDING state.

    Raises:
        HttpError: 400 if both event_id and event_series_id are supplied (mutually exclusive).
    """
    from common.models import FileExport
    from events.tasks import generate_questionnaire_export_task

    if event_id and event_series_id:
        raise HttpError(400, str(_("Cannot filter by both event_id and event_series_id.")))

    parameters: dict[str, str] = {
        "questionnaire_id": str(org_questionnaire.questionnaire_id),
    }
    if event_id:
        parameters["event_id"] = str(event_id)
    if event_series_id:
        parameters["event_series_id"] = str(event_series_id)

    export = FileExport.objects.create(
        requested_by=requested_by,
        export_type=FileExport.ExportType.QUESTIONNAIRE_SUBMISSIONS,
        parameters=parameters,
    )
    # Defer dispatch until after the surrounding transaction commits so the
    # worker can SELECT the FileExport row. With ATOMIC_REQUESTS=True, an
    # immediate .delay() races the request's commit and the task can fail
    # with FileExport.DoesNotExist.
    transaction.on_commit(lambda: generate_questionnaire_export_task.delay(str(export.id)))
    return export


def annotate_pending_evaluations(
    qs: QuerySet[OrganizationQuestionnaire],
) -> QuerySet[OrganizationQuestionnaire]:
    """Annotate each org questionnaire with its number of pending evaluations.

    Pending = a READY submission that either has no evaluation yet or whose
    evaluation is still in PENDING_REVIEW.

    Args:
        qs: The org-questionnaire queryset to annotate.

    Returns:
        The same queryset annotated with ``pending_evaluations_count``.
    """
    return qs.annotate(
        pending_evaluations_count=Count(
            "questionnaire__questionnaire_submissions",
            filter=Q(
                questionnaire__questionnaire_submissions__status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY
            )
            & (
                Q(questionnaire__questionnaire_submissions__evaluation__isnull=True)
                | Q(
                    questionnaire__questionnaire_submissions__evaluation__status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.PENDING_REVIEW
                )
            ),
        )
    )


def list_ready_submissions(
    questionnaire_id: UUID,
    params: "SubmissionFilterSchema",
    order_by: str = "-submitted_at",
) -> QuerySet[QuestionnaireSubmission]:
    """Return the READY submissions for a questionnaire, filtered for admin review.

    Args:
        questionnaire_id: The underlying questionnaire id.
        params: Submission filter schema (e.g. evaluation_status).
        order_by: Ordering field for the result (defaults to newest first).

    Returns:
        A distinct queryset of READY submissions, filtered and ordered.
    """
    qs = (
        SubmissionService(questionnaire_id)
        .get_submissions_queryset()
        .filter(status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY)
    )
    qs = params.filter(qs)
    return qs.distinct().order_by(order_by)
