"""The delete link of the answers of a guest (#2118)."""

import threading
import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction
from django.urls import reverse

from accounts.models import RevelUser
from common.models import FileExport
from events.models import Event, EventQuestionnaireSubmission, EventRSVP, Ticket
from events.service import guest_questionnaires
from events.service.event_manager import EligibilityService, NextStep
from events.service.guest_answers_tokens import delete_url_for_submission
from notifications.enums import DeliveryChannel, NotificationType
from notifications.models import Notification, NotificationDelivery
from questionnaires.evaluator import SubmissionEvaluator
from questionnaires.exceptions import SubmissionDeletedError
from questionnaires.models import (
    FreeTextAnswer,
    FreeTextQuestion,
    MultipleChoiceAnswer,
    Questionnaire,
    QuestionnaireEvaluation,
    QuestionnaireSubmission,
)
from questionnaires.tasks import evaluate_questionnaire_submission

from .conftest import EMAIL, Form, Sent, answers_page, confirm, delete_answers, make_form

pytestmark = pytest.mark.django_db

MANUAL = Questionnaire.QuestionnaireEvaluationMode.MANUAL


def _results() -> int:
    return Notification.objects.filter(notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT).count()


def _page(token: str) -> tuple[str, list[str], bool, bool]:
    body = answers_page(token).json()
    names = [q["name"] for q in body["questionnaires"]]
    return body["state"], names, body["ends_approval_everywhere"], body["keeps_verdict"]


def test_delete_before_the_click(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())
    assert _page(sent.delete_token) == ("pending", ["Admission"], False, False)

    response = delete_answers(sent.delete_token)

    assert response.status_code == 204
    assert response["Cache-Control"] == "no-store"
    assert _page(sent.delete_token) == ("deleted", [], False, False)
    assert confirm(sent.token).json()["code"] == "guest_questionnaires_expired"
    assert not QuestionnaireSubmission.objects.exists()


def test_delete_after_the_click_ends_the_approval(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    user = RevelUser.objects.get(email=EMAIL)
    assert EligibilityService(user, open_event).check_eligibility().allowed
    assert _results() == 1
    assert _page(sent.delete_token) == ("submitted", ["Admission"], True, False)

    assert delete_answers(sent.delete_token).status_code == 204

    assert not QuestionnaireSubmission.objects.exists()
    assert not QuestionnaireEvaluation.objects.exists()
    assert not MultipleChoiceAnswer.objects.exists()
    assert _results() == 0
    assert EligibilityService(user, open_event).check_eligibility().next_step == NextStep.COMPLETE_QUESTIONNAIRE
    assert _page(sent.delete_token) == ("deleted", [], False, False)
    assert delete_answers(sent.delete_token).status_code == 204


def test_the_page_changes_nothing(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    answers_page(sent.delete_token)
    assert click(sent.token).status_code == 200

    response = answers_page(sent.delete_token)

    assert response["Cache-Control"] == "no-store"
    assert QuestionnaireSubmission.objects.count() == 1
    assert _results() == 1


@pytest.mark.parametrize("per_event", [True, False])
def test_an_approval_shared_with_another_event(
    per_event: bool,
    open_event: Event,
    event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
) -> None:
    form = make_form(open_event, per_event=per_event)
    Event.objects.filter(pk=event.pk).update(
        accept_guest_questionnaires=True, can_attend_without_login=True, start=open_event.start, end=open_event.end
    )
    form.link.events.add(event)
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    user = RevelUser.objects.get(email=EMAIL)
    if per_event:
        assert click(send_answers(event, form.answers()).token).status_code == 200
    assert _page(sent.delete_token)[2] is not per_event

    assert delete_answers(sent.delete_token).status_code == 204

    # With per_event, the answers for the other event are not those of this link.
    assert QuestionnaireSubmission.objects.filter(user=user).count() == (1 if per_event else 0)


def _rejected(open_event: Event, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]) -> Sent:
    form = make_form(open_event, max_attempts=2, can_retake_after=timedelta(days=1))
    text = FreeTextQuestion.objects.create(questionnaire=form.link.questionnaire, question="Why?")
    Questionnaire.objects.filter(pk=form.link.questionnaire_id).update(evaluation_mode=MANUAL)
    answers = form.answers(correct=False)
    answers["free_text_answers"] = [{"question_id": str(text.pk), "answer": "Because."}]
    sent = send_answers(open_event, answers)
    assert click(sent.token).status_code == 200
    with_result = QuestionnaireEvaluation.objects.create(
        submission=QuestionnaireSubmission.objects.get(),
        status=QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED,
        score=10,
        comments="About the answer",
        raw_evaluation_data={"x": 1},
        proposed_status=QuestionnaireEvaluation.QuestionnaireEvaluationProposedStatus.REJECTED,
    )
    assert with_result.pk
    return sent


def test_a_rejected_result_stays_without_its_content(
    open_event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    sent = _rejected(open_event, send_answers, click)
    submission = QuestionnaireSubmission.objects.get()
    assert _page(sent.delete_token) == ("submitted", ["Admission"], True, True)

    with django_capture_on_commit_callbacks(execute=True):
        assert delete_answers(sent.delete_token).status_code == 204

    kept = QuestionnaireSubmission.objects.get()
    assert (kept.pk, kept.submitted_at) == (submission.pk, submission.submitted_at)
    assert kept.metadata == {**(submission.metadata or {}), "answers_deleted": True}
    evaluation = QuestionnaireEvaluation.objects.get()
    assert evaluation.status == QuestionnaireEvaluation.QuestionnaireEvaluationStatus.REJECTED
    assert (evaluation.score, evaluation.comments, evaluation.raw_evaluation_data, evaluation.proposed_status) == (
        None,
        None,
        None,
        None,
    )
    assert not MultipleChoiceAnswer.objects.exists()
    assert not FreeTextAnswer.objects.exists()
    assert _results() == 0
    assert _page(sent.delete_token) == ("deleted", [], False, False)
    assert delete_answers(sent.delete_token).status_code == 204
    assert evaluate_questionnaire_submission(str(kept.pk)) is None


def test_attempts_and_cooldown_still_count(
    open_event: Event, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = _rejected(open_event, send_answers, click)
    assert delete_answers(sent.delete_token).status_code == 204
    link = QuestionnaireSubmission.objects.get().questionnaire.org_questionnaires
    question = link.questionnaire.multiplechoicequestion_questions.get()
    answers = {
        "questionnaire_id": str(link.questionnaire_id),
        "multiple_choice_answers": [
            {"question_id": str(question.pk), "options_id": [str(question.options.first().pk)]}  # type: ignore[union-attr]
        ],
    }

    response = click(send_answers(open_event, answers).token)

    assert response.status_code == 400
    assert response.json()["detail"].startswith("You can retry after")
    Questionnaire.objects.filter(pk=link.questionnaire_id).update(can_retake_after=None, max_attempts=1)
    response = click(send_answers(open_event, answers).token)
    assert response.json()["detail"] == "You have reached the maximum number of attempts."


def test_later_answers_of_a_converted_guest_are_covered(
    open_event: Event, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    form = make_form(open_event, mode=MANUAL)
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    user = RevelUser.objects.get(email=EMAIL)
    user.guest = False
    user.save(update_fields=["guest"])
    later = QuestionnaireSubmission.objects.get()
    later.pk = None
    later.metadata = {"source_event": later.source_event}
    later.save()
    EventQuestionnaireSubmission.objects.create(
        user=user,
        event=open_event,
        questionnaire=form.link.questionnaire,
        submission=later,
        questionnaire_type=form.link.questionnaire_type,
    )

    assert delete_answers(sent.delete_token).status_code == 204

    assert not QuestionnaireSubmission.objects.exists()


def test_places_stay(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    user = RevelUser.objects.get(email=EMAIL)
    EventRSVP.objects.create(event=open_event, user=user, status=EventRSVP.RsvpStatus.YES)
    tier = open_event.ticket_tiers.get()
    Ticket.objects.create(event=open_event, tier=tier, user=user, guest_name="Sam")

    assert delete_answers(sent.delete_token).status_code == 204

    assert EventRSVP.objects.filter(user=user).exists()
    assert Ticket.objects.filter(user=user).exists()


def test_the_evaluation_of_deleted_answers_does_nothing(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert confirm(sent.token).status_code == 200  # the queued evaluation does not run
    submission_id = str(QuestionnaireSubmission.objects.get().pk)
    assert delete_answers(sent.delete_token).status_code == 204

    assert evaluate_questionnaire_submission(submission_id) is None

    assert not QuestionnaireEvaluation.objects.exists()


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_a_delete_between_the_result_and_its_notice_leaves_no_notice(
    status: str,
    open_event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    sent = send_answers(open_event, make_form(open_event, mode=MANUAL).answers())
    assert click(sent.token).status_code == 200
    with django_capture_on_commit_callbacks() as callbacks:
        QuestionnaireEvaluation.objects.create(
            submission=QuestionnaireSubmission.objects.get(), status=status, score=10, comments="About the answer"
        )
    assert callbacks
    assert delete_answers(sent.delete_token).status_code == 204

    for callback in callbacks:
        callback()

    assert _results() == 0


def test_a_delete_works_when_the_event_goes_after_the_lookup(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    real = guest_questionnaires._delete_link_target

    def look_up_then_lose_the_event(token: str) -> t.Any:
        target = real(token)
        Event.objects.filter(pk=open_event.pk).delete()
        return target

    with patch.object(guest_questionnaires, "_delete_link_target", look_up_then_lose_the_event):
        assert delete_answers(sent.delete_token).status_code == 204

    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_delete_works_while_the_notice_is_dispatched(
    open_event: Event, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    """Two real connections: the delivery of the notice commits only while the delete already runs."""
    sent = send_answers(open_event, make_form(open_event, mode=MANUAL).answers())
    assert click(sent.token).status_code == 200
    submission = QuestionnaireSubmission.objects.get()
    notice = Notification.objects.create(
        notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT,
        user=submission.user,
        context={"submission_id": str(submission.pk)},
    )
    delivery_is_written, delete_is_done = threading.Event(), threading.Event()

    def dispatch() -> None:
        try:
            with transaction.atomic():
                Notification.objects.select_for_update(no_key=True).get(pk=notice.pk)
                NotificationDelivery.objects.create(notification=notice, channel=DeliveryChannel.EMAIL)
                delivery_is_written.set()
                delete_is_done.wait(timeout=1)  # runs out: the delete waits for the row lock
        finally:
            connection.close()

    thread = threading.Thread(target=dispatch)
    thread.start()
    assert delivery_is_written.wait(timeout=5)
    response = delete_answers(sent.delete_token)
    delete_is_done.set()
    thread.join(timeout=10)

    assert response.status_code == 204, response.content
    assert not Notification.objects.filter(pk=notice.pk).exists()
    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.parametrize("token", ["", "nonsense", "tampered"])
def test_a_wrong_token_is_not_found(token: str, open_event: Event, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, make_form(open_event).answers())
    if token == "tampered":
        token = sent.delete_token + "x"

    assert answers_page(token).status_code == 404
    assert delete_answers(token).status_code == 404
    assert answers_page(sent.delete_token).json()["state"] == "pending"


def test_staff_views_work_for_deleted_content(
    open_event: Event,
    organization_owner_client: t.Any,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    django_capture_on_commit_callbacks: t.Any,
) -> None:
    sent = _rejected(open_event, send_answers, click)
    assert delete_answers(sent.delete_token).status_code == 204
    submission = QuestionnaireSubmission.objects.get()
    link = submission.questionnaire.org_questionnaires
    ids = {"org_questionnaire_id": link.pk}

    detail = organization_owner_client.get(
        reverse("api:get_submission_detail", kwargs={**ids, "submission_id": submission.pk})
    )
    listed = organization_owner_client.get(reverse("api:list_submissions", kwargs=ids))
    summary = organization_owner_client.get(reverse("api:questionnaire_summary", kwargs=ids))
    with django_capture_on_commit_callbacks(execute=True):
        export = organization_owner_client.post(reverse("api:export_submissions", kwargs=ids))

    assert detail.status_code == 200, detail.content
    assert detail.json()["answers"] == []
    assert listed.status_code == 200, listed.content
    assert listed.json()["count"] == 1
    assert summary.status_code == 200, summary.content
    assert export.status_code == 202, export.content
    assert FileExport.objects.get().status == FileExport.ExportStatus.READY


@pytest.mark.parametrize("rejected", [True, False])
def test_an_evaluation_that_runs_during_a_delete_writes_nothing(
    rejected: bool,
    open_event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
) -> None:
    if rejected:
        sent = _rejected(open_event, send_answers, click)
    else:
        sent = send_answers(open_event, make_form(open_event, mode=MANUAL).answers())
        assert click(sent.token).status_code == 200
    # The evaluator has read the submission before the delete.
    evaluator = SubmissionEvaluator(QuestionnaireSubmission.objects.get(), llm_evaluator=MagicMock())
    before = list(QuestionnaireEvaluation.objects.values_list("score", "updated_at"))
    assert delete_answers(sent.delete_token).status_code == 204

    with pytest.raises(SubmissionDeletedError):
        evaluator.evaluate()

    after = list(QuestionnaireEvaluation.objects.values_list("score", "updated_at"))
    assert after == ([(None, before[0][1])] if rejected else [])


@pytest.mark.parametrize("per_event", [False, True])
def test_the_link_works_after_the_event_is_deleted(
    open_event: Event, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any], per_event: bool
) -> None:
    form = make_form(open_event, per_event=per_event)
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    submission = QuestionnaireSubmission.objects.get()
    event_name = open_event.name
    Event.objects.get(pk=open_event.pk).delete()

    body = answers_page(sent.delete_token).json()
    assert (body["state"], body["event_name"]) == ("submitted", event_name)
    assert body["organization_name"] == form.link.organization.name
    assert delete_url_for_submission(submission.pk) is not None

    assert delete_answers(sent.delete_token).status_code == 204
    assert not QuestionnaireSubmission.objects.exists()
    assert answers_page(sent.delete_token).status_code == 404


@pytest.mark.parametrize("event_deleted", [False, True])
@pytest.mark.parametrize("per_event", [False, True])
def test_the_link_reaches_only_its_own_person(
    open_event: Event,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    per_event: bool,
    event_deleted: bool,
) -> None:
    form = make_form(open_event, per_event=per_event)
    mine = send_answers(open_event, form.answers())
    theirs = send_answers(open_event, form.answers(), email="other@example.com")
    assert click(mine.token).status_code == click(theirs.token).status_code == 200
    if event_deleted:
        Event.objects.get(pk=open_event.pk).delete()

    assert delete_answers(mine.delete_token).status_code == 204

    kept = QuestionnaireSubmission.objects.get()
    assert kept.user.email == "other@example.com"
    assert not kept.answers_deleted
    assert QuestionnaireEvaluation.objects.filter(submission=kept).exists()
    assert MultipleChoiceAnswer.objects.filter(submission=kept).exists()
    assert Notification.objects.filter(
        notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT, user=kept.user
    ).exists()
    assert _page(theirs.delete_token)[0] == "submitted"


def test_staff_cannot_evaluate_deleted_content(
    open_event: Event,
    form: Form,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    organization_owner_client: t.Any,
) -> None:
    sent = send_answers(open_event, form.answers(correct=False))
    assert click(sent.token).status_code == 200
    assert delete_answers(sent.delete_token).status_code == 204
    submission = QuestionnaireSubmission.objects.get()

    response = organization_owner_client.post(
        reverse(
            "api:evaluate_submission",
            kwargs={"org_questionnaire_id": form.link.pk, "submission_id": submission.pk},
        ),
        data={"status": "approved", "score": 100, "comments": "ok"},
        content_type="application/json",
    )

    assert response.status_code == 400, response.content
    evaluation = QuestionnaireEvaluation.objects.get(submission=submission)
    assert (evaluation.status, evaluation.comments) == ("rejected", None)


def test_the_link_survives_a_key_rotation(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], settings: t.Any
) -> None:
    old = "an-old-key-that-is-long-enough-for-a-test-0123456789"
    settings.UNSUBSCRIBE_SIGNING_KEYS = [old]
    sent = send_answers(open_event, form.answers())
    settings.UNSUBSCRIBE_SIGNING_KEYS = ["a-new-key-that-is-long-enough-for-a-test-0123456789", old]
    settings.SECRET_KEY = "another-secret-key-that-is-long-enough-0123456789"
    settings.SECRET_KEY_FALLBACKS = []

    assert answers_page(sent.delete_token).json()["state"] == "pending"
