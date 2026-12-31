"""Signal handlers for questionnaire notifications."""

import typing as t
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from common.models import SiteSettings
from events.utils.frontend_urls import frontend_base_url_for
from notifications.enums import NotificationType
from notifications.service.eligibility import get_staff_for_notification
from notifications.service.notification_helpers import notify_org_staff
from notifications.signals import notification_requested
from questionnaires.models import QuestionnaireEvaluation, QuestionnaireSubmission

if t.TYPE_CHECKING:
    from events.models import OrganizationQuestionnaire

logger = structlog.get_logger(__name__)


@receiver(post_save, sender=QuestionnaireSubmission)
def handle_questionnaire_submission(
    sender: type[QuestionnaireSubmission], instance: QuestionnaireSubmission, created: bool, **kwargs: t.Any
) -> None:
    """Send notifications when a questionnaire is submitted.

    Only sends notifications for event-related questionnaires.
    Notifies organization staff and owners.
    """
    if not created:
        return  # Only notify on creation

    # Get organization data to determine if this is event-related
    # Only send notifications for questionnaires linked to organizations
    from events.models import OrganizationQuestionnaire

    org_data = (
        OrganizationQuestionnaire.objects.filter(questionnaire_id=instance.questionnaire_id)
        .select_related("organization")
        .values_list("id", "organization_id", "organization__name", "organization__slug")
        .first()
    )

    if not org_data:
        # No organization linked, skip notifications
        logger.debug(
            "questionnaire_submission_no_org",
            submission_id=str(instance.id),
            questionnaire_id=str(instance.questionnaire_id),
        )
        return

    org_questionnaire_id, organization_id, organization_name, organization_slug = org_data

    # Build submission URL for admin view
    frontend_base_url = SiteSettings.get_solo().frontend_base_url
    submission_url = (
        f"{frontend_base_url}/org/{organization_slug}/admin/questionnaires/"
        f"{org_questionnaire_id}/submissions/{instance.id}"
    )

    # Staff and owners with evaluate_questionnaire; for an event's submission, for that event (#1913)
    source_event = instance.source_event
    staff_and_owners = get_staff_for_notification(
        organization_id,
        NotificationType.QUESTIONNAIRE_SUBMITTED,
        event_id=UUID(source_event["event_id"]) if source_event else None,
    )

    # Build base context
    context: dict[str, t.Any] = {
        "submission_id": str(instance.id),
        "questionnaire_name": instance.questionnaire.name,
        "submitter_email": instance.user.email,
        "submitter_name": instance.user.get_display_name(),
        "organization_id": str(organization_id),
        "organization_name": organization_name,
        "submission_url": submission_url,
    }

    # Add event info from submission metadata if available
    if source_event:
        context["event_id"] = source_event["event_id"]
        context["event_name"] = source_event["event_name"]

    # Convert to list before on_commit closure (queryset would be re-evaluated otherwise)
    staff_list = list(staff_and_owners)

    def send_notifications() -> None:
        notified = notify_org_staff(
            organization_id=organization_id,
            notification_type=NotificationType.QUESTIONNAIRE_SUBMITTED,
            context=context,
            sender=sender,
            recipients=staff_list,
        )

        logger.info(
            "questionnaire_submission_notifications_sent",
            submission_id=str(instance.id),
            organization_id=str(organization_id),
            recipients_count=notified,
        )

    transaction.on_commit(send_notifications)


@receiver(pre_save, sender=QuestionnaireEvaluation)
def capture_evaluation_old_status(
    sender: type[QuestionnaireEvaluation], instance: QuestionnaireEvaluation, **kwargs: t.Any
) -> None:
    """Capture the old status value before save for change detection."""
    if instance.pk:
        try:
            old_instance = QuestionnaireEvaluation.objects.get(pk=instance.pk)
            if old_instance.status != instance.status:
                instance._old_status = old_instance.status  # type: ignore[attr-defined]
        except QuestionnaireEvaluation.DoesNotExist:
            logger.debug("evaluation_not_found_for_old_status", pk=instance.pk)


def _add_link_context(
    context: dict[str, t.Any], instance: QuestionnaireEvaluation, org_questionnaire: "OrganizationQuestionnaire"
) -> None:
    """Add the event link (admission questionnaires) or the membership page link (membership ones)."""
    from events.models import Event, OrganizationQuestionnaire

    # Add event info from submission metadata (source_event) if available
    # This captures the exact event context where the questionnaire was submitted
    frontend_base_url = frontend_base_url_for(org_questionnaire.organization)
    source_event = instance.submission.source_event
    if org_questionnaire.questionnaire_type == OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP:
        # Joining an organization is not an event RSVP: link the membership page, never an event.
        if instance.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED:
            slug = org_questionnaire.organization.slug
            context["membership_url"] = f"{frontend_base_url}/org/{slug}/membership"
    elif source_event:
        context["event_id"] = source_event["event_id"]
        context["event_name"] = source_event["event_name"]
        context["event_url"] = f"{frontend_base_url}/events/{source_event['event_id']}"
        # Get requires_ticket for template conditional messaging
        try:
            event = Event.objects.only("requires_ticket").get(id=source_event["event_id"])
            context["requires_ticket"] = event.requires_ticket
        except Event.DoesNotExist:
            pass
    else:
        # Fallback: Get the first linked event from org_questionnaire
        # (for submissions created before metadata was added)
        first_event = org_questionnaire.events.first()
        if first_event:
            context["event_id"] = str(first_event.id)
            context["event_name"] = first_event.name
            context["event_url"] = f"{frontend_base_url}/events/{first_event.id}"
            context["requires_ticket"] = first_event.requires_ticket


def _schedule_membership_follow_ups(
    instance: QuestionnaireEvaluation, org_questionnaire: "OrganizationQuestionnaire"
) -> t.Callable[[], bool]:
    """Queue the follow-ups of an approved membership questionnaire; return a check for "the user was joined".

    #1834: an approved membership questionnaire that leaves nothing to choose joins the user. The join runs
    first, in its own robust callback: a crash is logged and never fails the evaluation. When it joined the
    user, the membership-granted welcome is their one notice and the result notice is skipped.

    #1818: the approval can also move a PENDING application into the staff queue (approval-required tier).
    Advancing it sends staff their one request notice even if the applicant never reads it again. After a join,
    the application is terminal and this is a no-op.
    """
    from events.models import OrganizationQuestionnaire

    joined = False
    if (
        instance.status != QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED
        or org_questionnaire.questionnaire_type != OrganizationQuestionnaire.QuestionnaireType.MEMBERSHIP
    ):
        return lambda: False
    submission = instance.submission

    def auto_join() -> None:
        from events.service.membership_manager.auto_join import auto_join_after_approval

        nonlocal joined
        joined = auto_join_after_approval(submission, org_questionnaire)

    def advance_applications() -> None:
        from events.service.membership_manager import advance_pending_applications

        nonlocal joined
        # An advance that completes a free application sends the welcome too: one notice is enough.
        joined = advance_pending_applications(submission.user, org_questionnaire.organization) or joined

    transaction.on_commit(auto_join, robust=True)
    transaction.on_commit(advance_applications, robust=True)
    return lambda: joined


@receiver(post_save, sender=QuestionnaireEvaluation)
def handle_questionnaire_evaluation(
    sender: type[QuestionnaireEvaluation], instance: QuestionnaireEvaluation, created: bool, **kwargs: t.Any
) -> None:
    """Send notifications when a questionnaire evaluation status changes to approved/rejected.

    Only sends notifications when status changes to APPROVED or REJECTED.
    Notifies the user who submitted the questionnaire.
    """
    # Check if this is a status change to approved/rejected
    if not hasattr(instance, "_old_status"):
        # No status change (either new or status didn't change)
        if not created:
            return

        # New evaluation - only notify if already approved/rejected
        if instance.status not in [
            QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
            QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        ]:
            return
    else:
        # Status changed - only notify for approved/rejected states
        if instance.status not in [
            QuestionnaireEvaluation.QuestionnaireEvaluationStatus.APPROVED,
            QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        ]:
            return

    # Get organization questionnaire with related data
    from events.models import OrganizationQuestionnaire

    org_questionnaire = (
        OrganizationQuestionnaire.objects.filter(questionnaire_id=instance.submission.questionnaire_id)
        .select_related("organization")
        .prefetch_related("events")
        .first()
    )

    if not org_questionnaire:
        logger.debug(
            "questionnaire_evaluation_no_org",
            evaluation_id=str(instance.id),
            submission_id=str(instance.submission_id),
        )
        return

    # Build context
    context: dict[str, t.Any] = {
        "submission_id": str(instance.submission_id),
        "questionnaire_name": instance.submission.questionnaire.name,
        "evaluation_status": instance.status.upper(),
        "evaluation_score": str(instance.score) if instance.score else None,
        "evaluation_comments": instance.comments,
        "organization_id": str(org_questionnaire.organization_id),
        "organization_name": org_questionnaire.organization.name,
    }

    _add_link_context(context, instance, org_questionnaire)

    # Cache values for on_commit closure
    submission_user = instance.submission.user
    evaluation_id = str(instance.id)
    submission_id = str(instance.submission_id)
    status = instance.status
    user_id = str(instance.submission.user_id)

    joined = _schedule_membership_follow_ups(instance, org_questionnaire)

    def send_notification() -> None:
        if joined():
            logger.info("questionnaire_evaluation_notification_replaced_by_join", evaluation_id=evaluation_id)
            return
        with transaction.atomic():
            # A guest can delete the answers since the evaluation (#2118). The context repeats the score and the
            # comments, so the row lock puts this notice before the delete, which removes it, or after it.
            submission = (
                QuestionnaireSubmission.objects.select_for_update(of=("self",), no_key=True)
                .filter(pk=submission_id)
                .first()
            )
            if submission is None or submission.answers_deleted:
                logger.info("questionnaire_evaluation_notification_skipped_deleted", evaluation_id=evaluation_id)
                return
            notification_requested.send(
                sender=sender,
                user=submission_user,
                notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT,
                context=context,
            )

        logger.info(
            "questionnaire_evaluation_notification_sent",
            evaluation_id=evaluation_id,
            submission_id=submission_id,
            status=status,
            user_id=user_id,
        )

    # Robust: the evaluation is committed, so a failed notice must not fail the request or the task.
    transaction.on_commit(send_notification, robust=True)
