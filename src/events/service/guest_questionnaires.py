"""Admission questionnaires for guests without an account (#2118)."""

from django.utils import timezone

from events import schema
from events.models import Event, EventToken, OrganizationQuestionnaire
from questionnaires.models import FileUploadQuestion


def list_for_event(event: Event) -> schema.GuestQuestionnaireListSchema:
    """List the admission questionnaires of the event and say if guests can answer them now.

    Args:
        event: The event.

    Returns:
        The questionnaires, those of the event series too. ``open`` is False when there is no questionnaire,
        when one of them asks for a file or after the apply deadline. With one of the two switches off, it is
        False and the list is empty: the names are for the guests of an event that accepts their answers.
    """
    if not (event.can_attend_without_login and event.accept_guest_questionnaires):
        return schema.GuestQuestionnaireListSchema(open=False, questionnaires=[])
    linked = list(
        OrganizationQuestionnaire.objects.screening(event=event.pk, series=event.event_series_id)
        .distinct()
        .select_related("questionnaire")
        .order_by("created_at", "id")
    )
    is_open = (
        bool(linked)
        and timezone.now() <= event.effective_apply_deadline
        # A question inside a section has the questionnaire FK too.
        and not FileUploadQuestion.objects.filter(questionnaire_id__in=[oq.questionnaire_id for oq in linked]).exists()
    )
    return schema.GuestQuestionnaireListSchema(
        open=is_open,
        questionnaires=[
            schema.GuestQuestionnaireItemSchema(id=oq.questionnaire_id, name=oq.questionnaire.name) for oq in linked
        ],
    )


def request_submission(
    event: Event,
    payload: schema.GuestQuestionnaireRequestSchema,
    *,
    event_token: EventToken | None,
) -> schema.GuestActionResponseSchema:
    """Take the answers of a guest and send the confirmation email.

    Args:
        event: The event.
        payload: The guest data and the answers.
        event_token: The invitation link token of the request, if any.
    """
    raise NotImplementedError


def confirm(token: str) -> schema.GuestQuestionnaireConfirmedSchema:
    """Submit the answers that the token confirms.

    Args:
        token: The token from the confirmation email.
    """
    raise NotImplementedError


def answers_page(token: str) -> schema.GuestAnswersPageSchema:
    """Show the state of the answers behind the link. It changes nothing.

    Args:
        token: The token from the email link.
    """
    raise NotImplementedError


def delete_answers(token: str) -> None:
    """Delete the answers behind the link.

    Args:
        token: The token from the email link.
    """
    raise NotImplementedError
