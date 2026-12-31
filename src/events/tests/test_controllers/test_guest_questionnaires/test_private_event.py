"""A guest answers, is approved and attends with one invitation link that has one use (#2118)."""

import re
import typing as t
from datetime import timedelta

import pytest
from django.core import mail
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from accounts.models import RevelUser
from api.tests.helpers.access import confirm_from_email, guest_buy, guest_rsvp
from api.tests.helpers.http import export_via_api, send_mail_to_real_addresses
from events.models import (
    Blacklist,
    Event,
    EventInvitation,
    EventQuestionnaireSubmission,
    EventRSVP,
    EventToken,
    OrganizationQuestionnaire,
    Ticket,
    TicketTier,
)
from notifications.enums import NotificationType
from notifications.models import Notification
from notifications.service.templates.registry import get_template
from questionnaires.models import QuestionnaireSubmission

from .conftest import EMAIL, Form, Sent, confirm, delete_answers

pytestmark = pytest.mark.django_db


@pytest.fixture
def link(open_event: Event, form: Form) -> EventToken:
    send_mail_to_real_addresses()
    Event.objects.filter(pk=open_event.pk).update(
        visibility=Event.Visibility.PRIVATE, event_type=Event.EventType.PRIVATE
    )
    open_event.refresh_from_db()
    return EventToken.objects.create(
        event=open_event, issuer=open_event.organization.owner, max_uses=1, invitation_payload={}
    )


def _attend(event: Event, path: str, email: str, link: str) -> t.Any:
    """Ask for a place without an account: an RSVP or one free ticket."""
    if path == "rsvp":
        return guest_rsvp(email, event, link=link)
    return guest_buy(email, TicketTier.objects.get(event=event, name="Free"), link=link)


def _prepare(event: Event, path: str) -> None:
    if path == "rsvp":
        return
    Event.objects.filter(pk=event.pk).update(requires_ticket=True)
    event.refresh_from_db()
    TicketTier.objects.create(
        event=event, name="Free", payment_method=TicketTier.PaymentMethod.FREE, visibility=TicketTier.Visibility.PUBLIC
    )


@pytest.mark.parametrize("path", ["rsvp", "free_ticket"])
def test_one_link_covers_the_answers_and_the_place(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    path: str,
) -> None:
    _prepare(open_event, path)
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    confirmed = click(sent.token)
    assert confirmed.status_code == 200
    assert confirmed.json()["event_token"] == link.pk
    link.refresh_from_db()
    assert link.uses == 0
    assert not EventInvitation.objects.exists()

    mail.outbox.clear()
    response = _attend(open_event, path, EMAIL, link.pk)
    assert response.status_code == 200, response.content
    assert confirm_from_email(EMAIL).status_code == 200

    user = RevelUser.objects.get(email=EMAIL)
    model: t.Any = EventRSVP if path == "rsvp" else Ticket
    assert model.objects.filter(user=user, event=open_event).count() == 1
    link.refresh_from_db()
    assert link.uses == 1


@pytest.mark.parametrize("end", ["used_up", "expired", "deleted"])
def test_a_link_that_ended_after_the_request(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent], end: str
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    if end == "deleted":
        link.delete()
    elif end == "used_up":
        EventToken.objects.filter(pk=link.pk).update(uses=1)
    else:
        EventToken.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))

    response = confirm(sent.token)

    assert response.status_code == 400
    assert response.json()["code"] == "guest_questionnaires_closed"
    assert not QuestionnaireSubmission.objects.exists()


@pytest.mark.parametrize("valid", [True, False])
def test_the_link_waives_the_deadline_at_the_click_while_it_is_valid(
    open_event: Event, form: Form, send_answers: t.Callable[..., Sent], valid: bool
) -> None:
    waiver = EventToken.objects.create(
        event=open_event,
        issuer=open_event.organization.owner,
        max_uses=1,
        invitation_payload={"waives_apply_deadline": True},
    )
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=waiver.pk)
    Event.objects.filter(pk=open_event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))
    if not valid:
        EventToken.objects.filter(pk=waiver.pk).update(uses=1)

    response = confirm(sent.token)

    if valid:
        assert response.status_code == 200
    else:
        assert response.json()["code"] == "guest_questionnaires_deadline_passed"


def test_a_refusal_returns_the_link_only_while_the_answers_wait(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent]
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    Event.objects.filter(pk=open_event.pk).update(accept_guest_questionnaires=False)

    assert confirm(sent.token).json()["event_token"] == link.pk

    assert delete_answers(sent.delete_token).status_code == 204
    gone = confirm(sent.token).json()
    assert (gone["code"], gone["event_token"]) == ("guest_questionnaires_expired", None)


def test_a_link_of_another_event_is_not_returned(
    open_event: Event, form: Form, event: Event, send_answers: t.Callable[..., Sent]
) -> None:
    other = EventToken.objects.create(event=event, issuer=event.organization.owner, invitation_payload={})
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=other.pk)

    assert confirm(sent.token).json()["event_token"] is None


@pytest.mark.parametrize("path", ["rsvp", "free_ticket"])
def test_asking_for_a_place_before_the_answers_does_not_use_the_link(
    open_event: Event, form: Form, link: EventToken, send_answers: t.Callable[..., Sent], path: str
) -> None:
    _prepare(open_event, path)
    mail.outbox.clear()

    assert _attend(open_event, path, EMAIL, link.pk).status_code == 200
    refused = confirm_from_email(EMAIL)

    assert refused.status_code == 400
    assert refused.json()["reason_code"] == "questionnaire_missing"
    link.refresh_from_db()
    assert link.uses == 0
    send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)  # still open to the guest


@pytest.mark.parametrize("answer", ["yes", "no", "maybe"])
def test_the_use_of_the_link_is_the_same_for_every_address(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    answer: t.Literal["yes", "no", "maybe"],
) -> None:
    assert click(send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk).token).status_code == 200

    for email in ("unknown@example.com", EMAIL):
        assert guest_rsvp(email, open_event, answer, link=link.pk).status_code == 200
        link.refresh_from_db()
        assert link.uses == 0
    assert not EventInvitation.objects.exists()


def _result_email(user: RevelUser) -> tuple[str, str]:
    notice = Notification.objects.get(user=user, notification_type=NotificationType.QUESTIONNAIRE_EVALUATION_RESULT)
    assert "?et=" not in str(notice.context)
    template = get_template(notice.notification_type)
    html = template.get_email_html_body(notice)
    assert html is not None
    return template.get_email_text_body(notice), html


@pytest.mark.parametrize("case", ["private", "used_up", "expired", "deleted", "rejected", "account", "without_link"])
def test_the_result_email_opens_a_private_event_for_an_approved_guest(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    case: str,
) -> None:
    if case == "without_link":
        Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PUBLIC)
    headers = {} if case == "without_link" else {"HTTP_X_EVENT_TOKEN": link.pk}
    sent = send_answers(open_event, form.answers(correct=case != "rejected"), **headers)
    assert click(sent.token).status_code == 200
    if case == "used_up":
        EventToken.objects.filter(pk=link.pk).update(uses=1)
    elif case == "expired":
        EventToken.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    elif case == "deleted":
        link.delete()
    elif case == "account":
        RevelUser.objects.filter(email=EMAIL).update(guest=False)
    elif case == "without_link":
        Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PRIVATE)

    for body in _result_email(RevelUser.objects.get(email=EMAIL)):
        assert f"/events/{open_event.pk}" in body
        assert (f"/events/{open_event.pk}?et={link.pk}" in body) is (case == "private")
        assert ("?et=" in body) is (case == "private")


def test_the_stored_link_is_in_no_response_or_export_and_goes_with_the_answers(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    organization_owner_client: t.Any,
) -> None:
    sent = send_answers(open_event, form.answers(correct=False), HTTP_X_EVENT_TOKEN=link.pk)
    assert click(sent.token).status_code == 200
    row = EventQuestionnaireSubmission.objects.get()
    assert row.guest_link == link.pk
    kwargs = {"org_questionnaire_id": form.link.pk}

    detail_url = reverse("api:get_submission_detail", kwargs={**kwargs, "submission_id": row.submission_id})
    list_url = reverse("api:list_submissions", kwargs=kwargs)
    detail, listing = organization_owner_client.get(detail_url), organization_owner_client.get(list_url)
    assert detail.status_code == listing.status_code == 200
    assert link.pk not in detail.content.decode() + listing.content.decode()
    assert detail.json()["answers_deleted"] is False
    assert listing.json()["results"][0]["answers_deleted"] is False
    _export, raw = export_via_api(row.user)
    assert str(row.pk) in raw
    assert "guest_link" not in raw
    assert link.pk not in raw

    assert delete_answers(sent.delete_token).status_code == 204
    assert not EventQuestionnaireSubmission.objects.exclude(guest_link="").exists()
    assert organization_owner_client.get(detail_url).json()["answers_deleted"] is True
    assert organization_owner_client.get(list_url).json()["results"][0]["answers_deleted"] is True


@pytest.mark.parametrize("path", ["rsvp", "private_tier"])
def test_one_use_gives_one_place(open_event: Event, link: EventToken, path: str) -> None:
    """The link is needed only to see the event or the tier: no rule asks for the invitation itself."""
    OrganizationQuestionnaire.objects.all().delete()
    Event.objects.filter(pk=open_event.pk).update(event_type=Event.EventType.PUBLIC)
    if path == "private_tier":
        Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PUBLIC)
        _prepare(open_event, "free_ticket")
        TicketTier.objects.filter(name="Free").update(visibility=TicketTier.Visibility.PRIVATE)
    open_event.refresh_from_db()
    emails = ("one@example.com", "two@example.com")
    for email in emails:
        assert _attend(open_event, path, email, link.pk).status_code == 200

    assert [confirm_from_email(email).status_code for email in emails] == [200, 410]

    model: t.Any = EventRSVP if path == "rsvp" else Ticket
    assert [row.user.email for row in model.objects.filter(event=open_event)] == [emails[0]]


@pytest.mark.parametrize("path", ["rsvp", "free_ticket"])
def test_the_invitation_notice_goes_out_once_at_the_click(open_event: Event, link: EventToken, path: str) -> None:
    OrganizationQuestionnaire.objects.all().delete()
    _prepare(open_event, path)
    notices = Notification.objects.filter(notification_type=NotificationType.INVITATION_RECEIVED)

    for _ in range(2):
        assert _attend(open_event, path, EMAIL, link.pk).status_code == 200
    assert not notices.exists()

    assert confirm_from_email(EMAIL).status_code == 200
    assert notices.count() == 1


@pytest.mark.parametrize("answer", ["no", "maybe"])
@pytest.mark.parametrize("change", ["banned", "link_ended_and_banned", "view_link_ended"])
def test_a_yes_can_always_be_changed_at_the_click(
    open_event: Event, link: EventToken, answer: t.Literal["no", "maybe"], change: str
) -> None:
    OrganizationQuestionnaire.objects.all().delete()
    EventToken.objects.filter(pk=link.pk).update(max_uses=0)
    if change == "view_link_ended":  # it opens the page, and it makes no invitation
        Event.objects.filter(pk=open_event.pk).update(event_type=Event.EventType.PUBLIC)
        EventToken.objects.filter(pk=link.pk).update(grants_invitation=False)
    assert guest_rsvp(EMAIL, open_event, link=link.pk).status_code == 200
    assert confirm_from_email(EMAIL).status_code == 200
    mail.outbox.clear()
    assert guest_rsvp(EMAIL, open_event, answer, link=link.pk).status_code == 200
    organization = open_event.organization
    if change != "view_link_ended":
        Blacklist.objects.create(organization=organization, email=EMAIL, created_by=organization.owner)
    if change != "banned":
        EventToken.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))

    response = confirm_from_email(EMAIL)

    assert response.status_code == 200, response.content
    assert EventRSVP.objects.get(event=open_event).status == answer


def test_a_banned_person_gets_the_reason_at_the_click(open_event: Event, link: EventToken) -> None:
    OrganizationQuestionnaire.objects.all().delete()
    assert guest_rsvp(EMAIL, open_event, link=link.pk).status_code == 200
    organization = open_event.organization
    Blacklist.objects.create(organization=organization, email=EMAIL, created_by=organization.owner)

    response = confirm_from_email(EMAIL)

    assert response.status_code == 400
    assert response.json()["allowed"] is False
    assert not EventRSVP.objects.exists()


def test_a_row_whose_link_is_gone_can_still_be_saved(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
) -> None:
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    assert click(sent.token).status_code == 200
    link.delete()

    EventQuestionnaireSubmission.objects.get().save()
    connection.check_constraints()

    for body in _result_email(RevelUser.objects.get(email=EMAIL)):
        assert "?et=" not in body


def test_a_tier_that_staff_took_from_the_link(open_event: Event, link: EventToken) -> None:
    OrganizationQuestionnaire.objects.all().delete()
    Event.objects.filter(pk=open_event.pk).update(event_type=Event.EventType.PUBLIC)
    _prepare(open_event, "free_ticket")
    tier = TicketTier.objects.get(name="Free")
    TicketTier.objects.filter(pk=tier.pk).update(
        visibility=TicketTier.Visibility.PRIVATE, restrict_visibility_to_linked_invitations=True
    )
    link.ticket_tiers.add(tier)
    EventToken.objects.filter(pk=link.pk).update(max_uses=0)
    assert _attend(open_event, "free_ticket", EMAIL, link.pk).status_code == 200
    link.ticket_tiers.clear()

    assert confirm_from_email(EMAIL).status_code == 404
    assert not Ticket.objects.exists()


@pytest.mark.parametrize("path", ["rsvp", "private_tier"])
def test_the_link_in_the_result_email_gives_the_place_on_a_public_page(
    open_event: Event,
    form: Form,
    link: EventToken,
    send_answers: t.Callable[..., Sent],
    click: t.Callable[[str], t.Any],
    path: str,
) -> None:
    """Everybody can open the page, but the RSVP needs the invitation, or the tier does."""
    event_type = Event.EventType.PRIVATE if path == "rsvp" else Event.EventType.PUBLIC
    Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PUBLIC, event_type=event_type)
    if path == "private_tier":
        _prepare(open_event, "free_ticket")
        TicketTier.objects.filter(name="Free").update(visibility=TicketTier.Visibility.PRIVATE)
    open_event.refresh_from_db()
    sent = send_answers(open_event, form.answers(), HTTP_X_EVENT_TOKEN=link.pk)
    assert click(sent.token).status_code == 200

    text, _html = _result_email(RevelUser.objects.get(email=EMAIL))
    found = re.search(r"\?et=([\w-]+)", text)
    assert found is not None
    mail.outbox.clear()
    assert _attend(open_event, path, EMAIL, found[1]).status_code == 200
    assert confirm_from_email(EMAIL).status_code == 200


@pytest.mark.parametrize("answer", ["no", "maybe"])
def test_changing_a_yes_takes_no_use_of_a_link(
    open_event: Event, link: EventToken, answer: t.Literal["no", "maybe"]
) -> None:
    OrganizationQuestionnaire.objects.all().delete()
    Event.objects.filter(pk=open_event.pk).update(visibility=Event.Visibility.PUBLIC, event_type=Event.EventType.PUBLIC)
    open_event.refresh_from_db()
    assert guest_rsvp(EMAIL, open_event).status_code == 200
    assert confirm_from_email(EMAIL).status_code == 200
    mail.outbox.clear()
    assert guest_rsvp(EMAIL, open_event, answer, link=link.pk).status_code == 200
    Event.objects.filter(pk=open_event.pk).update(status=Event.EventStatus.DRAFT)

    assert confirm_from_email(EMAIL).status_code == 200

    assert EventRSVP.objects.get(event=open_event).status == answer
    link.refresh_from_db()
    assert link.uses == 0
    assert not EventInvitation.objects.exists()
