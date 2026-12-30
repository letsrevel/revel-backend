"""What the confirmation answers when it refuses (#2118)."""

import typing as t
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from accounts.models import RevelUser
from events.models import Blacklist, Event, EventToken, OrganizationMember
from events.service.guest import create_guest_rsvp_token, validate_and_decode_guest_token
from questionnaires.models import FileUploadQuestion, QuestionnaireSubmission

from .conftest import EMAIL, Form, Sent, answers_page, confirm, delete_answers, make_form

pytestmark = pytest.mark.django_db


def _event_fields(event: Event) -> dict[str, t.Any]:
    return {
        "event_name": event.name,
        "event_slug": event.slug,
        "organization_slug": event.organization.slug,
        "questionnaire_id": None,
        "questionnaire_name": None,
    }


def _assert_refused(response: t.Any, code: str, event: Event) -> None:
    assert response.status_code == 400, response.content
    body = response.json()
    body.pop("detail")
    assert body == {"code": code, **_event_fields(event)}
    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.parametrize("field", ["can_attend_without_login", "accept_guest_questionnaires"])
def test_switch_off_after_the_request(
    field: str, open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers())
    Event.objects.filter(pk=open_event.pk).update(**{field: False})

    _assert_refused(confirm(sent.token), "guest_questionnaires_closed", open_event)


def test_file_question_added_after_the_request(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers())
    FileUploadQuestion.objects.create(questionnaire=form.link.questionnaire, question="CV")

    _assert_refused(confirm(sent.token), "guest_questionnaires_closed", open_event)


def test_deadline_passed_after_the_request(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())
    Event.objects.filter(pk=open_event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))

    _assert_refused(confirm(sent.token), "guest_questionnaires_deadline_passed", open_event)
    assert not RevelUser.objects.filter(email="guest@example.com").exists()


def test_answers_gone(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())
    cache.clear()

    _assert_refused(confirm(sent.token), "guest_questionnaires_expired", open_event)


def test_token_past_its_lifetime(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the token is old: the waiting answers are still there.
    monkeypatch.setattr("events.service.guest_answers_tokens.GUEST_ANSWERS_LIFETIME", timedelta(seconds=-1))
    sent = send_answers(open_event, form.answers())

    _assert_refused(confirm(sent.token), "guest_questionnaires_expired", open_event)


def test_deleted_event(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())
    Event.objects.filter(pk=open_event.pk).delete()

    response = confirm(sent.token)

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "guest_questionnaires_closed"
    assert [body[key] for key in ("event_name", "event_slug", "organization_slug")] == [None, None, None]
    assert answers_page(sent.delete_token).status_code == 404
    assert delete_answers(sent.delete_token).status_code == 204


def test_questionnaire_removed_after_the_request(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    second = make_form(open_event, "Second")
    sent = send_answers(open_event, form.answers(), second.answers())
    second.link.events.remove(open_event)

    response = confirm(sent.token)

    assert response.json()["code"] == "guest_questionnaire_refused"
    assert response.json()["questionnaire_id"] == second.id
    assert not QuestionnaireSubmission.objects.exists()


def test_bad_signature_names_no_event(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())

    response = confirm(sent.token[:-4] + ("AAAA" if sent.token[-4:] != "AAAA" else "BBBB"))

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid token."}


def test_rsvp_token_is_refused(open_event: Event) -> None:
    user = RevelUser.objects.create(username="g@example.com", email="g@example.com", guest=True)

    response = confirm(create_guest_rsvp_token(user, open_event.pk, "yes"))

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid token payload."}


def test_confirmation_token_is_no_guest_action_and_no_delete_token(
    open_event: Event,
    form: Form,
    send_answers: t.Callable[..., Sent],
) -> None:
    sent = send_answers(open_event, form.answers())

    with pytest.raises(Exception, match="Invalid token payload"):
        validate_and_decode_guest_token(sent.token)
    assert answers_page(sent.token).status_code == 404
    assert delete_answers(sent.token).status_code == 404
    assert confirm(sent.delete_token).json() == {"detail": "Invalid token."}


@pytest.mark.parametrize("ban", ["blacklisted", "banned_member"])
def test_a_person_with_a_ban_in_the_organization(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], ban: str
) -> None:
    organization = open_event.organization
    if ban == "blacklisted":
        Blacklist.objects.create(organization=organization, email=EMAIL, created_by=organization.owner)
    else:
        guest = RevelUser.objects.create_user(username=EMAIL, email=EMAIL, guest=True)
        OrganizationMember.objects.create(
            organization=organization, user=guest, status=OrganizationMember.MembershipStatus.BANNED
        )
    sent = send_answers(open_event, form.answers())  # the request does not show the ban

    response = confirm(sent.token)

    assert response.status_code == 400
    assert response.json()["code"] == "guest_questionnaires_closed"
    assert not QuestionnaireSubmission.objects.exists()


def test_an_event_that_is_a_draft_again(open_event: Event, form: Form, send_answers: t.Callable[..., Sent]) -> None:
    sent = send_answers(open_event, form.answers())
    Event.objects.filter(pk=open_event.pk).update(status=Event.EventStatus.DRAFT)

    assert confirm(sent.token).json()["code"] == "guest_questionnaires_closed"
    assert not QuestionnaireSubmission.objects.exists()


def test_a_private_event_whose_link_ended_after_the_request(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent]
) -> None:
    link = EventToken.objects.create(event=open_event, issuer=open_event.organization.owner, grants_invitation=False)
    Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PRIVATE)
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    link.delete()

    assert confirm(sent.token).status_code == 200
