"""API contract of the event and tier checkboxes (#2071): organizer writes, reads, errors and list queries."""

import json
import typing as t
import uuid

import pytest
from django.db import connection
from django.http import HttpRequest
from django.test.client import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pydantic import ValidationError

from accounts.models import RevelUser
from events import schema
from events.exception_handlers import HANDLERS
from events.exceptions import CheckboxChangedError, CheckboxDuplicateError, CheckboxError, CheckboxRequiredError
from events.models import (
    Announcement,
    Event,
    EventInvitation,
    EventInvitationRequest,
    EventRSVP,
    EventToken,
    Organization,
    Ticket,
    TicketTier,
)
from events.models.mixins import ResourceVisibility
from events.service import recurrence_service
from events.utils.checkboxes import checkbox_id
from polls.models import Poll
from questionnaires.models import Questionnaire

pytestmark = pytest.mark.django_db

EVENT_TEXT = "I accept the **house rules** of the event."
TIER_TEXT = "I am a student of the tier."
BOXES = [{"text": EVENT_TEXT, "required": True}, {"text": "Send me photos.", "required": False}]


def _out(text: str, required: bool = True) -> dict[str, t.Any]:
    return {"id": str(checkbox_id(text)), "text": text, "required": required}


def _send(client: Client, method: str, url: str, body: dict[str, t.Any], **headers: str) -> t.Any:
    return getattr(client, method)(url, data=json.dumps(body), content_type="application/json", **headers)


def _edit_body(event: Event, **extra: t.Any) -> dict[str, t.Any]:
    return {"name": event.name, "start": event.start.isoformat(), **extra}


def _create_body(event: Event, **extra: t.Any) -> dict[str, t.Any]:
    return _edit_body(event, name="New", visibility="public", event_type="public", **extra)


def _set_boxes(event: Event, tier: TicketTier | None = None) -> None:
    event.checkboxes = BOXES
    event.save()
    if tier:
        tier.checkboxes = [{"text": TIER_TEXT, "required": True}]
        tier.save()


class TestEventWrites:
    def test_create_read_echo_keep_and_clear(
        self, organization_owner_client: Client, organization: Organization, public_event: Event
    ) -> None:
        client = organization_owner_client
        url = reverse("api:create_event", kwargs={"slug": organization.slug})
        response = _send(client, "post", url, _create_body(public_event, checkboxes=BOXES))
        assert response.status_code == 200, response.content
        boxes = response.json()["checkboxes"]
        assert boxes == [_out(EVENT_TEXT), _out("Send me photos.", False)]

        event = Event.objects.get(pk=response.json()["id"])
        edit = reverse("api:edit_event", kwargs={"event_id": event.pk})
        # The output, ids included, is valid input.
        assert _send(client, "put", edit, _edit_body(event, checkboxes=boxes)).json()["checkboxes"] == boxes
        for keep in ({}, {"checkboxes": None}):
            assert _send(client, "put", edit, _edit_body(event, **keep)).json()["checkboxes"] == boxes, keep
        assert _send(client, "put", edit, _edit_body(event, checkboxes=[])).json()["checkboxes"] == []
        event.refresh_from_db()
        assert event.checkboxes == []

    def test_create_with_null_stores_an_empty_list(
        self, organization_owner_client: Client, organization: Organization, public_event: Event
    ) -> None:
        url = reverse("api:create_event", kwargs={"slug": organization.slug})
        response = _send(organization_owner_client, "post", url, _create_body(public_event, checkboxes=None))
        assert response.status_code == 200, response.content
        assert Event.objects.get(pk=response.json()["id"]).checkboxes == []

    @pytest.mark.parametrize(
        "boxes",
        [[{"text": f"box {i}"} for i in range(4)], [{"text": "   "}], [{"text": "a"}, {"text": "a"}]],
        ids=["four", "blank", "duplicate"],
    )
    def test_invalid_lists_are_422(
        self, organization_owner_client: Client, public_event: Event, boxes: list[dict[str, str]]
    ) -> None:
        url = reverse("api:edit_event", kwargs={"event_id": public_event.pk})
        response = _send(organization_owner_client, "put", url, _edit_body(public_event, checkboxes=boxes))
        assert response.status_code == 422, response.content


class TestTierWrites:
    def test_create_update_keep_and_clear(self, organization_owner_client: Client, public_event: Event) -> None:
        client = organization_owner_client
        url = reverse("api:create_ticket_tier", kwargs={"event_id": public_event.pk})
        response = _send(client, "post", url, {"name": "Box", "checkboxes": [{"text": TIER_TEXT}]})
        assert response.status_code == 200, response.content
        assert response.json()["checkboxes"] == [_out(TIER_TEXT)]

        tier_url = reverse(
            "api:update_ticket_tier", kwargs={"event_id": public_event.pk, "tier_id": response.json()["id"]}
        )
        for keep in ({"name": "Box"}, {"checkboxes": None}, {"checkboxes": [_out(TIER_TEXT)]}):
            assert _send(client, "put", tier_url, keep).json()["checkboxes"] == [_out(TIER_TEXT)], keep
        assert _send(client, "put", tier_url, {"checkboxes": []}).json()["checkboxes"] == []
        assert TicketTier.objects.get(pk=response.json()["id"]).checkboxes == []

    def test_public_tier_list_of_the_event_shows_them(self, client: Client, public_event: Event) -> None:
        _set_boxes(public_event, public_event.ticket_tiers.get())
        response = client.get(reverse("api:tier_list", kwargs={"event_id": public_event.pk}))
        assert response.json()[0]["checkboxes"] == [_out(TIER_TEXT)]
        detail = client.get(reverse("api:get_event", kwargs={"event_id": public_event.pk}))
        assert detail.json()["checkboxes"][0] == _out(EVENT_TEXT)


class TestSeriesTemplate:
    def test_propagation_and_is_modified(
        self, organization_owner_client: Client, organization: Organization, public_event: Event
    ) -> None:
        series = recurrence_service.create_recurring_event_series(
            organization,
            recurrence_data={"frequency": "weekly", "weekdays": [0], "dtstart": public_event.start},
            series_name="Weekly",
            series_description=None,
            event_data={"name": "Weekly", "start": public_event.start, "end": public_event.end},
            auto_publish=False,
            generation_window_weeks=2,
        )
        occurrence = Event.objects.filter(event_series=series, is_template=False).order_by("start").first()
        assert occurrence is not None
        kwargs = {"slug": organization.slug, "series_id": str(series.pk)}
        url = reverse("api:update_series_template", kwargs=kwargs)
        response = _send(organization_owner_client, "patch", f"{url}?propagate=all_future", {"checkboxes": BOXES})
        assert response.status_code == 200, response.content
        occurrence.refresh_from_db()
        assert [box["text"] for box in occurrence.checkboxes] == [EVENT_TEXT, "Send me photos."]
        assert occurrence.is_modified is False

        template = organization_owner_client.get(reverse("api:get_series_template_event", kwargs=kwargs))
        assert template.json()["checkboxes"][0] == _out(EVENT_TEXT)

        edit = reverse("api:edit_event", kwargs={"event_id": occurrence.pk})
        _send(organization_owner_client, "put", edit, _edit_body(occurrence, checkboxes=template.json()["checkboxes"]))
        occurrence.refresh_from_db()
        assert occurrence.is_modified is False  # an identical resend is no edit
        _send(organization_owner_client, "put", edit, _edit_body(occurrence, checkboxes=[{"text": "Other"}]))
        occurrence.refresh_from_db()
        assert occurrence.is_modified is True


def _queries(client: Client, url: str, params: dict[str, t.Any] | None = None) -> tuple[bytes, list[str]]:
    with CaptureQueriesContext(connection) as ctx:
        response = client.get(url, params or {})
    assert response.status_code == 200, response.content
    return response.content, [q["sql"] for q in ctx.captured_queries]


def _assert_not_loaded(content: bytes, queries: list[str], table: str | None = None) -> None:
    """No checkbox text in the body, and no query (of ``table``, when given) selects the column."""
    assert EVENT_TEXT.encode() not in content
    assert TIER_TEXT.encode() not in content
    selected = [sql for sql in queries if table is None or f'FROM "{table}"' in sql]
    assert selected, "no query matched: the assertion would be empty"
    assert [sql for sql in selected if '."checkboxes"' in sql] == []


class TestListsDoNotLoadTexts:
    @pytest.fixture
    def related(self, public_event: Event, organization_owner_user: RevelUser) -> Event:
        """An event with texts, and one row for the owner in each list that nests it or its tier."""
        tier = public_event.ticket_tiers.get()
        _set_boxes(public_event, tier)
        user = organization_owner_user
        Ticket.objects.create(event=public_event, tier=tier, user=user, guest_name="Owner")
        EventInvitation.objects.create(event=public_event, user=user).tiers.add(tier)
        EventInvitationRequest.objects.create(event=public_event, user=user)
        EventRSVP.objects.create(event=public_event, user=user, status=EventRSVP.RsvpStatus.YES)
        EventToken.objects.create(event=public_event, issuer=user).ticket_tiers.add(tier)
        return public_event

    @pytest.mark.parametrize(
        ("url_name", "params"),
        [
            ("api:list_events", {}),
            ("api:calendar_events", {}),
            ("api:dashboard_events", {"owner": "true"}),
            ("api:dashboard_calendar", {"owner": "true"}),
            ("api:dashboard_tickets", {}),
            ("api:dashboard_invitations", {"exclude_accepted": "false"}),
            ("api:dashboard_invitation_requests", {}),
            ("api:dashboard_rsvps", {}),
        ],
    )
    def test_cross_event_lists(
        self, organization_owner_client: Client, related: Event, url_name: str, params: dict[str, str]
    ) -> None:
        if "calendar" in url_name:
            params = {**params, "year": str(related.start.year)}
        content, queries = _queries(organization_owner_client, reverse(url_name), params)
        assert str(related.pk).encode() in content
        _assert_not_loaded(content, queries)

    @pytest.mark.parametrize(
        ("url_name", "table"),
        [
            # The route also reads the one event for its permission check: look at the list query only.
            ("api:list_tickets", "events_ticket"),
            ("api:list_event_tokens", "events_eventtoken"),
            ("api:list_invitation_requests", "events_eventinvitationrequest"),
            ("api:list_event_invitations", "events_eventinvitation"),
        ],
    )
    def test_staff_lists_of_one_event(
        self, organization_owner_client: Client, related: Event, url_name: str, table: str
    ) -> None:
        content, queries = _queries(organization_owner_client, reverse(url_name, kwargs={"event_id": related.pk}))
        assert json.loads(content)["count"] == 1
        _assert_not_loaded(content, queries, table)

    def test_token_list_does_not_load_the_texts_of_its_tiers(
        self, organization_owner_client: Client, related: Event
    ) -> None:
        url = reverse("api:list_event_tokens", kwargs={"event_id": related.pk})
        _assert_not_loaded(*_queries(organization_owner_client, url), "events_tickettier")

    def test_announcements_and_polls_do_not_load_the_event_texts(
        self, organization_owner_client: Client, organization_owner_user: RevelUser, related: Event
    ) -> None:
        Announcement.objects.create(
            organization=related.organization,
            event=related,
            title="Hi",
            body="Hello",
            created_by=organization_owner_user,
            status=Announcement.AnnouncementStatus.SENT,
            sent_at=timezone.now(),
        )
        questionnaire = Questionnaire.objects.create(name="Poll")
        Poll.objects.create(
            organization=related.organization,
            event=related,
            questionnaire=questionnaire,
            status=Poll.PollStatus.OPEN,
            result_timing=Poll.PollResultTiming.AFTER_VOTE,
            vote_visibility=ResourceVisibility.PUBLIC,
            result_visibility=ResourceVisibility.PUBLIC,
        )
        for url, table in (
            (reverse("api:event_announcements", kwargs={"event_id": related.pk}), "events_announcement"),
            (reverse("api:list_polls"), "polls_poll"),
        ):
            _assert_not_loaded(*_queries(organization_owner_client, url), table)

    def test_event_list_and_tier_list_query_counts(self, client: Client, related: Event) -> None:
        events_url = reverse("api:list_events")
        tiers_url = reverse("api:tier_list", kwargs={"event_id": related.pk})
        counts = (len(_queries(client, events_url)[1]), len(_queries(client, tiers_url)[1]))
        TicketTier.objects.create(event=related, name="Second", checkboxes=BOXES)
        content, tier_queries = _queries(client, tiers_url)
        assert len(json.loads(content)) == 2
        assert (len(_queries(client, events_url)[1]), len(tier_queries)) == counts
        assert not [
            sql for sql in tier_queries if '"events_event"."checkboxes"' in sql and 'FROM "events_tickettier"' in sql
        ]


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (CheckboxRequiredError, 400, "checkbox_required"),
        (CheckboxDuplicateError, 400, "checkbox_duplicate"),
        (CheckboxChangedError, 409, "checkbox_changed"),
    ],
)
def test_error_handler_renders_status_code_and_ids(error: type[CheckboxError], status: int, code: str) -> None:
    box = uuid.uuid4()
    handler = next(HANDLERS[cls] for cls in error.__mro__ if cls in HANDLERS)
    response = handler(HttpRequest(), error([box]))
    body = json.loads(response.content)
    assert response.status_code == status
    assert body["code"] == code
    assert body["checkbox_ids"] == [str(box)]
    assert body["detail"]
    assert set(body) == {"detail", "code", "checkbox_ids"}


def test_purchase_payloads_default_to_no_answers_and_take_a_strict_bool() -> None:
    assert schema.RSVPNoteSchema().checkboxes == []
    assert schema.SeriesPassCheckoutPayload().checkboxes == []
    with pytest.raises(ValidationError):
        schema.RSVPNoteSchema.model_validate({"checkboxes": [{"id": str(uuid.uuid4()), "accepted": "yes"}]})
