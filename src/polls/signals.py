"""Block question/option/section mutations when the questionnaire belongs to a non-DRAFT poll.

These receivers fire on **every** ``MultipleChoiceQuestion`` / ``FreeTextQuestion`` /
``FileUploadQuestion`` / ``MultipleChoiceOption`` / ``QuestionnaireSection`` write across
the whole platform — including event admission/feedback questionnaires that have no
poll. Each write therefore pays one ``SELECT ... FOR UPDATE`` against ``polls_poll``
(an indexed OneToOne lookup that returns at most one row). The locking lookup is
deliberate: a cheaper ``EXISTS`` would reintroduce the check-then-act race documented
on :func:`_guard`. Questionnaire authoring is not a hot path, so the cost is accepted.
"""

import contextlib
import contextvars
import typing as t
import uuid

from django.db import transaction
from django.db.models.signals import pre_delete, pre_save
from django.dispatch import receiver

from events.models import Event, Organization
from polls.exceptions import PollQuestionLockedError
from questionnaires.models import (
    FileUploadQuestion,
    FreeTextQuestion,
    MultipleChoiceOption,
    MultipleChoiceQuestion,
    Questionnaire,
    QuestionnaireSection,
)

# When set, :func:`_guard` is a no-op. Used by ``poll_service.delete_poll`` to let the
# questionnaire-cascade delete tear down a non-DRAFT poll's questions/options/sections
# without the lockdown rejecting the (legitimate) teardown.
_suppress_lock: contextvars.ContextVar[bool] = contextvars.ContextVar("polls_suppress_question_lock", default=False)


@contextlib.contextmanager
def suppress_question_lock() -> t.Iterator[None]:
    """Disable the DRAFT question-lockdown guard for the duration of the block.

    Deleting a poll deletes its questionnaire, whose cascade deletes the
    questions/options/sections — which would otherwise trip :func:`_guard`
    (the poll is non-DRAFT) and roll the whole delete back. Suppressing the
    guard for the cascade lets a legitimate delete through. Scope it as tightly
    as possible: only wrap the delete, never broader work, so concurrent
    question edits on OTHER polls keep their protection.
    """
    token = _suppress_lock.set(True)
    try:
        yield
    finally:
        _suppress_lock.reset(token)


def _questionnaire_id_from_instance(instance: t.Any) -> uuid.UUID | None:
    # All guarded models expose either ``.questionnaire_id`` (Question / Section)
    # or reach the questionnaire through ``.question.questionnaire_id`` (Option).
    if hasattr(instance, "questionnaire_id"):
        return t.cast(uuid.UUID | None, instance.questionnaire_id)
    if hasattr(instance, "question"):
        question = instance.question
        return t.cast(uuid.UUID | None, getattr(question, "questionnaire_id", None))
    return None


def _guard(instance: t.Any) -> None:
    """Reject question/option/section mutations on a non-DRAFT poll.

    The previous implementation used a plain ``filter().first()`` to read
    ``Poll.status``. That left a check-then-act race window where a concurrent
    transaction could transition the poll from DRAFT to OPEN (or DRAFT to any
    other status) AFTER the read and BEFORE the question-write committed —
    silently allowing a question edit on a poll that should have been locked.

    Wrap the lookup in an explicit ``transaction.atomic`` and acquire
    ``SELECT FOR UPDATE`` on the poll row so concurrent lifecycle transitions
    block until the question write commits or rolls back. Django tolerates
    nested ``atomic()`` calls (savepoints), so this is safe even when the
    caller already opened its own transaction.
    """
    if _suppress_lock.get():
        return

    from polls.models import Poll

    questionnaire_id = _questionnaire_id_from_instance(instance)
    if questionnaire_id is None:
        return
    with transaction.atomic():
        poll = Poll.objects.select_for_update().filter(questionnaire_id=questionnaire_id).only("status").first()
        if poll is None:
            return
        if poll.status != Poll.PollStatus.DRAFT:
            raise PollQuestionLockedError()


@receiver(pre_save, sender=MultipleChoiceQuestion)
@receiver(pre_save, sender=FreeTextQuestion)
@receiver(pre_save, sender=FileUploadQuestion)
@receiver(pre_save, sender=MultipleChoiceOption)
@receiver(pre_save, sender=QuestionnaireSection)
def _block_save(sender: t.Any, instance: t.Any, **kwargs: t.Any) -> None:
    _guard(instance)


@receiver(pre_delete, sender=MultipleChoiceQuestion)
@receiver(pre_delete, sender=FreeTextQuestion)
@receiver(pre_delete, sender=FileUploadQuestion)
@receiver(pre_delete, sender=MultipleChoiceOption)
@receiver(pre_delete, sender=QuestionnaireSection)
def _block_delete(sender: t.Any, instance: t.Any, **kwargs: t.Any) -> None:
    _guard(instance)


@receiver(pre_delete, sender=Event)
def _delete_event_polls(sender: t.Any, instance: Event, **kwargs: t.Any) -> None:
    """Delete the polls of an event together with their questionnaires and votes (#1816).

    ``Poll.event`` cascades from the event to the poll, but the poll's questionnaire (and the
    ``QuestionnaireSubmission`` rows, which are the votes) hang on the other side of a OneToOne
    that cascades the other way. Without this receiver they stay behind, orphaned. Owner decision:
    the votes go with the event.

    A receiver covers every Event delete path: REST, MCP, an event series delete (``pre_delete``
    fires for each event inside the collector), Django admin, and the events that an organization
    cascade deletes. It covers only polls with an event. Organization-level polls (no event) are
    deleted by :func:`_delete_organization_polls` (#1820).

    Lock order: this runs inside ``Event.delete()``, so after every lock the delete services take
    (``lock_for_cascade_delete``, the guards, the discount code locks). Its own order is
    Poll (by pk) -> Questionnaire and submissions. ``vote()`` locks the Poll row, so a concurrent
    vote waits here and then finds no poll.

    The outer collector later deletes the already-gone Poll rows by pk. That affects 0 rows and is
    harmless. A refused cascade (``ProtectedError`` in ``collect``) never reaches this receiver.
    """
    from polls.models import Poll

    questionnaire_ids = list(
        Poll.objects.select_for_update()
        .filter(event=instance)
        .order_by("pk")
        .values_list("questionnaire_id", flat=True)
    )
    if not questionnaire_ids:
        return
    with suppress_question_lock():
        Questionnaire.objects.filter(pk__in=questionnaire_ids).delete()


@receiver(pre_delete, sender=Organization)
def _delete_organization_polls(sender: t.Any, instance: Organization, **kwargs: t.Any) -> None:
    """Delete the organization-level polls with their questionnaires and votes (#1820).

    ``Poll.organization`` cascades from the organization to the poll, but the poll's questionnaire
    (and the ``QuestionnaireSubmission`` rows, which are the votes) hang on the other side of a
    OneToOne that cascades the other way. Without this receiver they stay behind, orphaned.

    It covers only polls without an event. Event polls are handled by :func:`_delete_event_polls`
    when the cascade deletes the events.

    Lock order: this runs inside ``Organization.delete()``, so after the locks the delete service
    takes. Its own order is Poll (by pk) -> Questionnaire and submissions.
    """
    from polls.models import Poll

    questionnaire_ids = list(
        Poll.objects.select_for_update()
        .filter(organization=instance, event__isnull=True)
        .order_by("pk")
        .values_list("questionnaire_id", flat=True)
    )
    if not questionnaire_ids:
        return
    with suppress_question_lock():
        Questionnaire.objects.filter(pk__in=questionnaire_ids).delete()
