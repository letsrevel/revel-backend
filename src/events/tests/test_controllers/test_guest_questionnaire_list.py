"""The guest questionnaire switch and the public list of admission questionnaires (#2118)."""

import json
import typing as t
from datetime import timedelta

import pytest
from django.db import connection
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from events.models import Event, EventSeries, EventToken, OrganizationQuestionnaire
from events.service.duplication import duplicate_event
from questionnaires.models import FileUploadQuestion, Questionnaire, QuestionnaireSection

pytestmark = pytest.mark.django_db


def _link(
    event: Event,
    name: str = "Admission",
    *,
    status: str = Questionnaire.QuestionnaireStatus.PUBLISHED,
    kind: str = OrganizationQuestionnaire.QuestionnaireType.ADMISSION,
) -> OrganizationQuestionnaire:
    questionnaire = Questionnaire.objects.create(name=name, status=status)
    link = OrganizationQuestionnaire.objects.create(
        organization=event.organization, questionnaire=questionnaire, questionnaire_type=kind
    )
    link.events.add(event)
    return link


def _list(event: Event, **headers: t.Any) -> t.Any:
    return Client().get(reverse("api:list_guest_questionnaires", kwargs={"event_id": event.pk}), **headers)


@pytest.fixture
def open_event(public_event: Event) -> Event:
    public_event.can_attend_without_login = True
    public_event.accept_guest_questionnaires = True
    public_event.save(update_fields=["can_attend_without_login", "accept_guest_questionnaires"])
    return public_event


def test_switch_is_off_by_default(public_event: Event) -> None:
    public_event.refresh_from_db()

    assert public_event.accept_guest_questionnaires is False


def test_owner_sets_the_switch(organization_owner_client: Client, event: Event) -> None:
    payload = {"name": event.name, "start": event.start.isoformat(), "accept_guest_questionnaires": True}

    response = organization_owner_client.put(
        reverse("api:edit_event", kwargs={"event_id": event.pk}),
        data=json.dumps(payload),
        content_type="application/json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["accept_guest_questionnaires"] is True
    event.refresh_from_db()
    assert event.accept_guest_questionnaires is True


def test_duplicate_copies_the_switch(open_event: Event) -> None:
    copy = duplicate_event(open_event, "Copy", open_event.start + timedelta(days=7))

    copy.refresh_from_db()
    assert copy.accept_guest_questionnaires is True


def test_open_when_both_switches_are_on(open_event: Event) -> None:
    link = _link(open_event)

    response = _list(open_event)

    assert response.status_code == 200
    assert response.json() == {
        "open": True,
        "questionnaires": [{"id": str(link.questionnaire_id), "name": "Admission"}],
    }


@pytest.mark.parametrize("switch", ["accept_guest_questionnaires", "can_attend_without_login"])
def test_closed_and_empty_when_a_switch_is_off(open_event: Event, switch: str) -> None:
    _link(open_event)
    Event.objects.filter(pk=open_event.pk).update(**{switch: False})

    assert _list(open_event).json() == {"open": False, "questionnaires": []}


def test_closed_without_questionnaire(open_event: Event) -> None:
    assert _list(open_event).json() == {"open": False, "questionnaires": []}


@pytest.mark.parametrize("in_section", [False, True])
def test_closed_when_a_questionnaire_asks_for_a_file(open_event: Event, in_section: bool) -> None:
    _link(open_event, "No files")
    link = _link(open_event, "With file")
    section = None
    if in_section:
        section = QuestionnaireSection.objects.create(questionnaire=link.questionnaire, name="S", order=1)
    FileUploadQuestion.objects.create(questionnaire=link.questionnaire, section=section, question="Upload")

    body = _list(open_event).json()

    assert body["open"] is False
    assert len(body["questionnaires"]) == 2


def test_closed_after_the_deadline(open_event: Event) -> None:
    _link(open_event)
    Event.objects.filter(pk=open_event.pk).update(apply_before=timezone.now() - timedelta(minutes=1))

    assert _list(open_event).json()["open"] is False


def test_draft_and_non_admission_questionnaires_are_not_listed(open_event: Event) -> None:
    _link(open_event, "Draft", status=Questionnaire.QuestionnaireStatus.DRAFT)
    _link(open_event, "Feedback", kind=OrganizationQuestionnaire.QuestionnaireType.FEEDBACK)

    assert _list(open_event).json() == {"open": False, "questionnaires": []}


def test_series_questionnaire_is_listed_once(open_event: Event, event_series: EventSeries) -> None:
    Event.objects.filter(pk=open_event.pk).update(event_series=event_series)
    link = _link(open_event)
    link.event_series.add(event_series)
    series_only = Questionnaire.objects.create(name="Series", status=Questionnaire.QuestionnaireStatus.PUBLISHED)
    OrganizationQuestionnaire.objects.create(
        organization=open_event.organization, questionnaire=series_only
    ).event_series.add(event_series)

    body = _list(open_event).json()

    assert [q["name"] for q in body["questionnaires"]] == ["Admission", "Series"]


def test_private_event_needs_a_token(private_event: Event) -> None:
    Event.objects.filter(pk=private_event.pk).update(can_attend_without_login=True, accept_guest_questionnaires=True)
    _link(private_event)

    assert _list(private_event).status_code == 404

    token = EventToken.objects.create(event=private_event, issuer=private_event.organization.owner)
    response = _list(private_event, HTTP_X_EVENT_TOKEN=token.pk)

    assert response.status_code == 200
    assert len(response.json()["questionnaires"]) == 1


def test_query_count_does_not_grow_with_the_questionnaires(open_event: Event) -> None:
    _link(open_event, "One")
    with CaptureQueriesContext(connection) as one:
        assert len(_list(open_event).json()["questionnaires"]) == 1

    _link(open_event, "Two")
    _link(open_event, "Three")
    with CaptureQueriesContext(connection) as three:
        assert len(_list(open_event).json()["questionnaires"]) == 3

    assert len(three) == len(one)


def test_one_questionnaire_sent_twice_is_refused(open_event: Event) -> None:
    link = _link(open_event)
    submission = {"questionnaire_id": str(link.questionnaire_id)}

    response = Client().post(
        reverse("api:submit_guest_questionnaires", kwargs={"event_id": open_event.pk}),
        data=json.dumps({"email": "guest@example.com", "submissions": [submission, submission]}),
        content_type="application/json",
    )

    assert response.status_code == 422
    assert "only once" in response.content.decode()


@pytest.mark.parametrize("method", ["get", "delete"])
def test_link_routes_are_not_stored_in_a_cache(method: str) -> None:
    # No token: the answer is an error, and it must not stay in a cache.
    response = getattr(Client(), method)(reverse("api:get_guest_answers"))

    assert response.status_code == 422
    assert response["Cache-Control"] == "no-store"
