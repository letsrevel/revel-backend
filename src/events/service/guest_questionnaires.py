"""Admission questionnaires for guests without an account (#2118).

A guest sends the answers, then confirms them with a link in an email. Nothing is in the database before the
click: the answers wait in ``guest_answers_store``. A second link deletes them, before or after the click.
"""

import secrets
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from ninja.errors import HttpError

from accounts.jwt import consume_one_shot_token
from accounts.models import RevelUser
from accounts.service.account_erasure import lock_account_for_checkout
from common.exception_handlers import format_validation_error
from events import schema
from events.exceptions import (
    GuestQuestionnaireDeadlineError,
    GuestQuestionnaireError,
    GuestQuestionnaireExpiredError,
    GuestQuestionnaireRefusedError,
    GuestQuestionnairesClosedError,
)
from events.models import Event, EventQuestionnaireSubmission, EventToken, OrganizationQuestionnaire
from events.service import guest_answers_store as answers_store
from events.service import guest_answers_tokens as answers_tokens
from events.service.event_questionnaire_service import queue_evaluation, submit_event_questionnaire
from events.service.guest import (
    _request_language,
    assert_guest_address_allowed,
    get_or_create_guest_user,
)
from events.service.invitations import is_apply_deadline_passed, is_apply_deadline_passed_for_user
from events.service.tokens import get_event_token
from events.tasks.guest_questionnaires import send_guest_questionnaire_confirmation
from notifications.enums import NotificationType
from notifications.models import Notification
from questionnaires.exceptions import (
    CROSS_QUESTIONNAIRE_MESSAGE,
    MISSING_MANDATORY_MESSAGE,
    CrossQuestionnaireSubmissionError,
    DisallowedMultipleAnswersError,
    MissingMandatoryAnswerError,
)
from questionnaires.models import (
    FileUploadAnswer,
    FileUploadQuestion,
    FreeTextAnswer,
    MultipleChoiceAnswer,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.schema import QuestionnaireSubmissionSchema
from questionnaires.service.submission_service import SubmissionService, lock_submissions_of

logger = structlog.get_logger(__name__)


def _accepts_guests(event: Event) -> bool:
    # A guest has no login to complete a profile, so an approval would lead nowhere.
    return event.can_attend_without_login and event.accept_guest_questionnaires and not event.requires_full_profile


def _screening(event: Event) -> list[OrganizationQuestionnaire]:
    """The admission questionnaires of the event and of its series, in the order of the list."""
    return list(
        OrganizationQuestionnaire.objects.screening(event=event.pk, series=event.event_series_id)
        .distinct()
        .select_related("questionnaire")
        .order_by("created_at", "id")
    )


def _asks_for_files(linked: list[OrganizationQuestionnaire]) -> bool:
    # A question inside a section has the questionnaire FK too.
    return FileUploadQuestion.objects.filter(questionnaire_id__in=[oq.questionnaire_id for oq in linked]).exists()


def _open_questionnaires(event: Event) -> dict[UUID, OrganizationQuestionnaire]:
    """The questionnaires that a guest can answer, by questionnaire id.

    Raises:
        GuestQuestionnairesClosedError: A switch is off, the event needs a full profile, there is no
            questionnaire or one asks for a file.
    """
    if not _accepts_guests(event):
        raise GuestQuestionnairesClosedError()
    linked = _screening(event)
    if not linked or _asks_for_files(linked):
        raise GuestQuestionnairesClosedError()
    return {oq.questionnaire_id: oq for oq in linked}


def _deadline_passed(event: Event, event_token: EventToken | None) -> bool:
    """True after the apply deadline, unless the invitation link of the request waives it."""
    if not is_apply_deadline_passed(event, None):
        return False
    return not (
        event_token is not None
        and event_token.event_id == event.id
        and event_token.grants_invitation
        and (event_token.invitation_payload or {}).get("waives_apply_deadline") is True
    )


def _as_submission(answers: schema.GuestQuestionnaireAnswersSchema) -> QuestionnaireSubmissionSchema:
    """The answers of a guest as a final submission."""
    return QuestionnaireSubmissionSchema(
        questionnaire_id=answers.questionnaire_id,
        multiple_choice_answers=answers.multiple_choice_answers,
        free_text_answers=answers.free_text_answers,
        status=QuestionnaireSubmission.QuestionnaireSubmissionStatus.READY,
    )


def list_for_event(event: Event, *, event_token: EventToken | None) -> schema.GuestQuestionnaireListSchema:
    """List the admission questionnaires of the event and say if guests can answer them now.

    Args:
        event: The event.
        event_token: The invitation link token of the request, if any.

    Returns:
        The questionnaires, those of the event series too. ``open`` is False when there is no questionnaire,
        when one of them asks for a file or after the apply deadline (an invitation link can waive it). With one
        of the two switches off, or on an event that needs a full profile, it is False and the list is empty: the
        names are for the guests of an event that accepts their answers.
    """
    if not _accepts_guests(event):
        return schema.GuestQuestionnaireListSchema(open=False, questionnaires=[])
    linked = _screening(event)
    is_open = bool(linked) and not _deadline_passed(event, event_token) and not _asks_for_files(linked)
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

    Nothing is written to the database. Every address that can use a guest action gets the same response, also
    when its email limit is reached and no email goes out.

    Args:
        event: The event.
        payload: The guest data and the answers.
        event_token: The invitation link token of the request, if any.

    Returns:
        The response that asks the guest to read the email.

    Raises:
        GuestQuestionnaireError: The event does not take these answers now.
        QuestionnaireException: The answers do not fit a questionnaire.
        GuestAccountExistsError: 400 with ``code`` if the email belongs to a non-guest account.
        HttpError: 403 if the email is banned or its guest account is inactive.
    """
    if not _accepts_guests(event):
        raise GuestQuestionnairesClosedError()
    if _deadline_passed(event, event_token):
        raise GuestQuestionnaireDeadlineError()
    linked = _open_questionnaires(event)
    for answers in payload.submissions:
        if answers.questionnaire_id not in linked:
            raise GuestQuestionnaireRefusedError(questionnaire_id=answers.questionnaire_id)
    for answers in payload.submissions:
        SubmissionService(answers.questionnaire_id).validate(_as_submission(answers))

    email = payload.email.lower()
    assert_guest_address_allowed(email)
    response = schema.GuestActionResponseSchema(message=str(_("Please check your email to confirm your answers")))
    if not answers_store.take_email_slot(email):
        logger.info("guest_questionnaire_email_limit_reached", event_id=str(event.id))
        return response

    # A new id for each request. It says nothing about the address.
    batch = secrets.token_urlsafe(24)
    language = _request_language()
    answers_store.store(
        batch,
        answers_store.GuestAnswers(
            email=email,
            first_name=payload.first_name,
            last_name=payload.last_name,
            pronouns=payload.pronouns,
            language=language,
            event_id=event.id,
            event_token=event_token.pk if event_token is not None and event_token.event_id == event.id else None,
            submissions=payload.submissions,
        ),
    )
    token = answers_tokens.create_confirm_token(event.id, batch)
    delete_token = answers_tokens.create_delete_token(batch, event.id)

    def send() -> None:
        send_guest_questionnaire_confirmation.delay(email, token, delete_token, str(event.id), language)

    transaction.on_commit(send)
    return response


@transaction.atomic
def confirm(token: str) -> schema.GuestQuestionnaireConfirmedSchema:
    """Submit the answers that the token confirms, all of them or none.

    A refusal saves nothing: the link and the waiting answers stay as they were.

    Args:
        token: The token from the confirmation email.

    Returns:
        The event and the submitted questionnaires.

    Raises:
        HttpError: 400 if the signature or the type of the token is wrong.
        GuestQuestionnaireError: The answers are gone, or the event or a questionnaire does not take them.
        GuestAccountExistsError: 400 with ``code`` if the email belongs to a non-guest account by now.
    """
    payload, ended = answers_tokens.decode_confirm_token(token)
    event = Event.objects.select_related("organization").filter(pk=payload.event_id).first()
    entry: answers_store.GuestAnswers | None = None
    try:
        if ended:
            raise GuestQuestionnaireExpiredError()
        answers_store.lock_batch(payload.batch)
        entry = answers_store.load(payload.batch)
        if entry is None or entry.event_id != payload.event_id:
            entry = None
            raise GuestQuestionnaireExpiredError()
        if event is None:
            raise GuestQuestionnairesClosedError()
        return _confirm(token, payload.batch, event, entry)
    except GuestQuestionnaireError as error:
        if event is not None:
            error.event_token = entry.event_token if entry else None
            error.event_name = event.name
            error.event_slug = event.slug
            error.organization_slug = event.organization.slug
        raise


def _confirm(
    token: str, batch: str, event: Event, entry: answers_store.GuestAnswers
) -> schema.GuestQuestionnaireConfirmedSchema:
    """The steps of a confirmation. Runs inside the transaction of :func:`confirm`, with the lock of the batch."""
    linked = _open_questionnaires(event)

    answers_store.lock_address(entry.email)
    with translation.override(entry.language):
        user = get_or_create_guest_user(entry.email, entry.first_name, entry.last_name, entry.pronouns)
    # The account row comes before every other row lock.
    lock_account_for_checkout(user)
    # The link is read, not claimed: the RSVP or the ticket needs its use later. It counts only while it is valid.
    link = get_event_token(entry.event_token) if entry.event_token else None
    # The event as an account sees it: not a draft, and not with a ban in the organization.
    allowed_ids = [event.pk] if link is not None and link.event_id == event.pk else None
    if not Event.objects.for_user(user, include_past=True, allowed_ids=allowed_ids).filter(pk=event.pk).exists():
        raise GuestQuestionnairesClosedError()
    if _deadline_passed(event, link) and is_apply_deadline_passed_for_user(event, user):
        raise GuestQuestionnaireDeadlineError()

    # One order for the submission locks of every confirmation.
    for answers in sorted(entry.submissions, key=lambda item: item.questionnaire_id):
        org_questionnaire = linked.get(answers.questionnaire_id)
        if org_questionnaire is None:
            raise GuestQuestionnaireRefusedError(questionnaire_id=answers.questionnaire_id)
        _submit(
            user_answers=answers, org_questionnaire=org_questionnaire, event=event, user=user, batch=batch, link=link
        )

    consume_one_shot_token(token)

    def discard_waiting_answers() -> None:
        answers_store.discard(batch)

    transaction.on_commit(discard_waiting_answers, robust=True)
    sent = {answers.questionnaire_id for answers in entry.submissions}
    return schema.GuestQuestionnaireConfirmedSchema(
        event_id=event.id,
        event_name=event.name,
        event_slug=event.slug,
        organization_slug=event.organization.slug,
        requires_ticket=event.requires_ticket,
        event_token=entry.event_token,
        questionnaires=[
            schema.GuestQuestionnaireResultItemSchema(
                questionnaire_id=questionnaire_id,
                name=oq.questionnaire.name,
                requires_evaluation=oq.requires_evaluation,
            )
            for questionnaire_id, oq in linked.items()
            if questionnaire_id in sent
        ],
    )


def _submit(
    *,
    user_answers: schema.GuestQuestionnaireAnswersSchema,
    org_questionnaire: OrganizationQuestionnaire,
    event: Event,
    user: RevelUser,
    batch: str,
    link: EventToken | None,
) -> None:
    """Submit one questionnaire and queue its evaluation.

    Raises:
        GuestQuestionnaireRefusedError: The answers no longer fit, or the person cannot submit again.
    """
    service = SubmissionService(user_answers.questionnaire_id)
    try:
        submission = submit_event_questionnaire(
            user=user,
            event=event,
            questionnaire_service=service,
            org_questionnaire=org_questionnaire,
            submission_schema=_as_submission(user_answers),
            guest_batch=batch,
        )
    except HttpError as error:
        detail = str(error.message)
    except CrossQuestionnaireSubmissionError:
        detail = str(CROSS_QUESTIONNAIRE_MESSAGE)
    except MissingMandatoryAnswerError:
        detail = str(MISSING_MANDATORY_MESSAGE)
    except DisallowedMultipleAnswersError as error:
        detail = format_validation_error(error)
    else:
        if link is not None and link.event_id == event.pk:
            EventQuestionnaireSubmission.objects.filter(submission=submission).update(guest_link=link.pk)
        queue_evaluation(submission, org_questionnaire, service.questionnaire)
        return
    raise GuestQuestionnaireRefusedError(
        detail,
        questionnaire_id=org_questionnaire.questionnaire_id,
        questionnaire_name=org_questionnaire.questionnaire.name,
    )


def _delete_link_target(token: str) -> tuple[str, UUID, Event | None]:
    """The request id, the event id and the event (None when it is deleted) behind a delete token.

    Raises:
        Http404: The token is not valid.
    """
    decoded = answers_tokens.decode_delete_token(token)
    if decoded is None:
        raise Http404()
    batch, event_id = decoded
    return batch, event_id, Event.objects.select_related("organization").filter(pk=event_id).first()


def _sent_by_batch(batch: str, event: Event | None) -> list[tuple[UUID, UUID]]:
    """The (questionnaire id, user id) pairs that the request submitted, in lock order."""
    if event is not None:
        rows = EventQuestionnaireSubmission.objects.filter(event=event, submission__metadata__guest_batch=batch)
        pairs = sorted(set(rows.values_list("questionnaire_id", "user_id")))
        # No rows: check that the event was not deleted since the lookup.
        if pairs or Event.objects.filter(pk=event.pk).exists():
            return pairs
    # The rows that tie the answers to the event went with it. The answers did not.
    # ponytail: no index on the metadata, so this reads all submissions; only for a deleted event.
    orphans = QuestionnaireSubmission.objects.filter(metadata__guest_batch=batch)
    return sorted(set(orphans.values_list("questionnaire_id", "user_id")))


def _per_event(pairs: list[tuple[UUID, UUID]]) -> dict[UUID, bool]:
    return dict(
        OrganizationQuestionnaire.objects.filter(questionnaire_id__in=[qid for qid, _user in pairs]).values_list(
            "questionnaire_id", "per_event"
        )
    )


def _answers_in_scope(
    pairs: list[tuple[UUID, UUID]], per_event: dict[UUID, bool], event_id: UUID
) -> QuerySet[QuestionnaireSubmission]:
    """The final submissions that the delete link covers.

    These are all the submissions of the person for the questionnaires of the request, later ones too. For a
    questionnaire that is answered separately for each event, only those of this event.
    """
    scope = Q(pk__in=[])
    for questionnaire_id, user_id in pairs:
        match = Q(questionnaire_id=questionnaire_id, user_id=user_id)
        if per_event.get(questionnaire_id, True):
            match &= Q(metadata__source_event__event_id=str(event_id))
        scope |= match
    return QuestionnaireSubmission.objects.ready().filter(scope)


def _names_after_event_deletion(submission: QuestionnaireSubmission) -> tuple[str, str]:
    """The names of the deleted event (as it was at the submission) and of its organization."""
    source_event = submission.source_event
    linked = (
        OrganizationQuestionnaire.objects.select_related("organization")
        .filter(questionnaire_id=submission.questionnaire_id)
        .first()
    )
    return (source_event["event_name"] if source_event else "", linked.organization.name if linked else "")


def answers_page(token: str) -> schema.GuestAnswersPageSchema:
    """Show the state of the answers behind the link. It changes nothing.

    Args:
        token: The token from the email link.

    Returns:
        The state, and what a delete does.

    Raises:
        Http404: The token is not valid, or the event is deleted and no answers are left.
    """
    batch, event_id, event = _delete_link_target(token)
    pairs = _sent_by_batch(batch, event)
    per_event = _per_event(pairs)
    kept = [
        submission
        for submission in _answers_in_scope(pairs, per_event, event_id).select_related("questionnaire", "evaluation")
        if not submission.answers_deleted
    ]
    state = schema.GuestAnswersState.SUBMITTED
    names = {submission.questionnaire_id: submission.questionnaire.name for submission in kept}
    ends_approval_everywhere = any(not per_event.get(questionnaire_id, True) for questionnaire_id in names)
    keeps_verdict = any(
        getattr(submission, "evaluation", None) is not None
        and submission.evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED
        for submission in kept
    )
    if event is not None:
        event_name, organization_name = event.name, event.organization.name
    elif kept:
        event_name, organization_name = _names_after_event_deletion(kept[0])
    else:
        raise Http404()
    if not kept:
        entry = answers_store.load(batch)
        if entry is not None and entry.event_id == event_id:
            state = schema.GuestAnswersState.PENDING
            waiting = [answers.questionnaire_id for answers in entry.submissions]
            names = dict(Questionnaire.objects.filter(pk__in=waiting).values_list("id", "name"))
        else:
            state = schema.GuestAnswersState.DELETED
    return schema.GuestAnswersPageSchema(
        state=state,
        event_name=event_name,
        organization_name=organization_name,
        questionnaires=[
            schema.GuestQuestionnaireItemSchema(id=questionnaire_id, name=name)
            for questionnaire_id, name in sorted(names.items(), key=lambda item: (item[1], item[0]))
        ],
        ends_approval_everywhere=ends_approval_everywhere,
        keeps_verdict=keeps_verdict,
    )


@transaction.atomic
def delete_answers(token: str) -> None:
    """Delete the answers behind the link.

    A rejected submission stays without its content, so the attempt limit and the waiting time still count.
    Every other submission is deleted. Tickets, RSVPs and member register rows do not change.

    Args:
        token: The token from the email link.

    Raises:
        Http404: The token is not valid.
    """
    batch, event_id, event = _delete_link_target(token)
    answers_store.lock_batch(batch)
    answers_store.discard(batch)
    pairs = _sent_by_batch(batch, event)
    for questionnaire_id, user_id in pairs:
        lock_submissions_of(user_id, questionnaire_id)
    ids = list(_answers_in_scope(pairs, _per_event(pairs), event_id).values_list("pk", flat=True))
    submissions = list(
        QuestionnaireSubmission.objects.select_for_update(of=("self",)).filter(pk__in=ids).order_by("pk")
    )
    if not submissions:
        return
    # Read after the row locks, so that no evaluation changes under this delete.
    rejected = set(
        QuestionnaireEvaluation.objects.filter(
            submission__in=submissions,
            status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        ).values_list("submission_id", flat=True)
    )
    _blank([submission for submission in submissions if submission.pk in rejected])
    QuestionnaireSubmission.objects.filter(pk__in=[s.pk for s in submissions if s.pk not in rejected]).delete()
    # The result notices repeat the score and the comments. The row locks come first: a dispatch that writes the
    # deliveries of a notice commits them before this delete looks for them.
    notices = Notification.objects.filter(
        user_id__in=[submission.user_id for submission in submissions],
        notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT,
        context__submission_id__in=[str(submission.pk) for submission in submissions],
    )
    locked = list(notices.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    Notification.objects.filter(pk__in=locked).delete()
    logger.info("guest_answers_deleted", event_id=str(event_id), submissions=len(submissions), kept=len(rejected))


def _blank(submissions: list[QuestionnaireSubmission]) -> None:
    """Remove the content of rejected submissions. The rows, their times and their status stay."""
    for model in (MultipleChoiceAnswer, FreeTextAnswer, FileUploadAnswer):
        model.objects.filter(submission__in=submissions).delete()
    # ``update()`` sends no signal, so no result email goes out.
    QuestionnaireEvaluation.objects.filter(submission__in=submissions).update(
        score=None, comments=None, raw_evaluation_data=None, proposed_status=None
    )
    EventQuestionnaireSubmission.objects.filter(submission__in=submissions).update(guest_link="")
    for submission in submissions:
        submission.metadata = {**(submission.metadata or {}), "answers_deleted": True}
    QuestionnaireSubmission.objects.bulk_update(submissions, ["metadata"])
