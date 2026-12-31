"""The two emails that carry the links of a guest (#2118)."""

import typing as t

import pytest
from django.core import mail

from accounts.models import RevelUser
from events.models import Event
from events.service.guest_answers_tokens import decode_delete_token
from events.tasks import send_guest_questionnaire_confirmation
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from questionnaires.models import QuestionnaireSubmission

from .conftest import EMAIL, FIRST_NAME, LAST_NAME, Form, Sent, post_request

pytestmark = pytest.mark.django_db

DELETE_PATH = "/events/delete-answers?token="


def _parts(message: t.Any) -> list[str]:
    return [message.body, message.alternatives[0][0]]


def test_confirmation_email_has_both_links(open_event: Event) -> None:
    mail.outbox.clear()

    send_guest_questionnaire_confirmation(EMAIL, "the-token", "the-delete-token", str(open_event.pk), "en")

    assert len(mail.outbox) == 1
    for part in _parts(mail.outbox[0]):
        assert "/events/confirm-questionnaire?token=the-token" in part
        assert f"{DELETE_PATH}the-delete-token" in part
        assert "send your answers with one click" in part
        assert "does not see your answers before that click" in part
        assert "24 hours" in part
        assert open_event.name in part


def test_confirmation_email_has_no_typed_name(
    open_event: Event, form: Form, django_capture_on_commit_callbacks: t.Any
) -> None:
    mail.outbox.clear()

    with django_capture_on_commit_callbacks(execute=True):
        assert post_request(open_event, [form.answers()]).status_code == 200

    assert len(mail.outbox) == 1
    for part in _parts(mail.outbox[0]):
        assert FIRST_NAME not in part
        assert LAST_NAME not in part


def _result_notice() -> Notification:
    return Notification.objects.get(notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT)


def test_result_email_of_a_guest_has_the_delete_link(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    sent = send_answers(open_event, form.answers())
    assert click(sent.token).status_code == 200
    notice = _result_notice()
    template = get_template(NotificationType.QUESTIONNAIRE_EVALUATION_RESULT)

    for body in (template.get_email_text_body(notice), template.get_email_html_body(notice)):
        assert body is not None
        assert DELETE_PATH in body
        token = body.split(DELETE_PATH)[1].split()[0].split('"')[0]
        assert decode_delete_token(token) == decode_delete_token(sent.delete_token)

    assert DELETE_PATH not in str(notice.context)
    assert DELETE_PATH not in template.get_in_app_body(notice)
    assert DELETE_PATH not in template.get_telegram_body(notice)


def test_result_email_of_another_submission_has_no_delete_link(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], click: t.Callable[[str], t.Any]
) -> None:
    assert click(send_answers(open_event, form.answers()).token).status_code == 200
    submission = QuestionnaireSubmission.objects.get()
    submission.metadata = {"source_event": submission.source_event}
    submission.save(update_fields=["metadata"])
    template = get_template(NotificationType.QUESTIONNAIRE_EVALUATION_RESULT)
    notice = _result_notice()

    for body in (template.get_email_text_body(notice), template.get_email_html_body(notice)):
        assert body is not None
        assert DELETE_PATH not in body
    assert RevelUser.objects.filter(email=EMAIL).exists()
